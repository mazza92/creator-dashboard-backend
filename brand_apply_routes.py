"""
Creator Apply for Brand PR — roster apply, no cold email to the brand.

Reuses attempt_unlock() for the 3/month quota. Status lives on
brand_pr_applications, not the email-pitch pipeline.
"""

from services.db_ddl import ensure_index, ensure_columns
from flask import Blueprint, request, jsonify
from psycopg2.extras import RealDictCursor, Json
import json
import re
import threading
import traceback

from pr_crm_routes import (
    get_creator_id_from_session,
    get_db_connection,
    attempt_unlock,
    get_creator_unlock_balance,
    convert_decimals,
)
from services.pg_hotpath_schema import (
    columns_ready,
    public_column_exists,
    public_table_exists,
    tables_ready,
)

brand_apply_bp = Blueprint("brand_apply", __name__, url_prefix="/api/pr-crm")

_TIKTOK_ID_RE = re.compile(r"(?:video|player/v1)/(\d{8,})")
_IG_CODE_RE = re.compile(r"instagram\.com/(?:p|reel|tv)/([A-Za-z0-9_-]+)")
_SCHEMA_READY = False
_SCHEMA_LOCK = threading.Lock()
STALE_APPLICATION_DAYS = 14
_APPLY_TABLES = ("brand_pr_applications", "brand_pr_events")
_APPLY_COLUMNS = (
    ("pr_brands", "pr_example_posts"),
    ("pr_brands", "pr_social_profile"),
    ("creators", "shipping_address"),
    ("brand_pr_applications", "source"),
)


def _apply_schema_present(cursor) -> bool:
    return tables_ready(cursor, _APPLY_TABLES) and columns_ready(cursor, _APPLY_COLUMNS)


def _ensure_schema(cursor, conn=None):
    """Idempotent. Never ALTER pr_brands/creators on the hot apply path once columns exist."""
    global _SCHEMA_READY
    if _SCHEMA_READY:
        return
    with _SCHEMA_LOCK:
        if _SCHEMA_READY:
            return
        try:
            if _apply_schema_present(cursor):
                _SCHEMA_READY = True
                return
            cursor.execute("SET LOCAL lock_timeout = '2s'")
            if not public_table_exists(cursor, "brand_pr_applications"):
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS brand_pr_applications (
                        id SERIAL PRIMARY KEY,
                        creator_id INTEGER NOT NULL REFERENCES creators(id) ON DELETE CASCADE,
                        brand_id INTEGER NOT NULL REFERENCES pr_brands(id) ON DELETE CASCADE,
                        status VARCHAR(32) NOT NULL DEFAULT 'review',
                        selected_posts JSONB NOT NULL DEFAULT '[]'::jsonb,
                        shipping_address JSONB,
                        agreed_at TIMESTAMPTZ,
                        applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        UNIQUE (creator_id, brand_id)
                    )
                    """
                )
            if not public_column_exists(cursor, "pr_brands", "pr_example_posts"):
                ensure_columns(cursor, 
                    "ALTER TABLE pr_brands ADD COLUMN IF NOT EXISTS pr_example_posts JSONB"
                )
            if not public_column_exists(cursor, "pr_brands", "pr_social_profile"):
                ensure_columns(cursor, 
                    "ALTER TABLE pr_brands ADD COLUMN IF NOT EXISTS pr_social_profile JSONB"
                )
            if not public_column_exists(cursor, "creators", "shipping_address"):
                ensure_columns(cursor, 
                    "ALTER TABLE creators ADD COLUMN IF NOT EXISTS shipping_address JSONB"
                )
            ensure_index(cursor, """
                CREATE INDEX IF NOT EXISTS idx_brand_pr_applications_creator
                ON brand_pr_applications(creator_id, applied_at DESC)
                """)
            if not public_column_exists(cursor, "brand_pr_applications", "source"):
                ensure_columns(cursor, 
                    "ALTER TABLE brand_pr_applications ADD COLUMN IF NOT EXISTS source VARCHAR(32)"
                )
            if not public_table_exists(cursor, "brand_pr_events"):
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS brand_pr_events (
                        id SERIAL PRIMARY KEY,
                        creator_id INTEGER NOT NULL REFERENCES creators(id) ON DELETE CASCADE,
                        brand_id INTEGER,
                        event VARCHAR(64) NOT NULL,
                        source VARCHAR(32),
                        meta JSONB NOT NULL DEFAULT '{}'::jsonb,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                    """
                )
            ensure_index(cursor, """
                CREATE INDEX IF NOT EXISTS idx_brand_pr_events_event
                ON brand_pr_events(event, created_at DESC)
                """)
            ensure_index(cursor, """
                CREATE INDEX IF NOT EXISTS idx_brand_pr_events_creator
                ON brand_pr_events(creator_id, created_at DESC)
                """)
            if conn:
                conn.commit()
            _SCHEMA_READY = True
        except Exception as exc:
            if conn:
                try:
                    conn.rollback()
                except Exception:
                    pass
            print(f"[brand-apply] schema ensure skipped: {exc}")
            try:
                if _apply_schema_present(cursor):
                    _SCHEMA_READY = True
            except Exception:
                pass


_CLIENT_EVENTS = frozenset({
    "apply_home_view",
    "apply_opened",
    "apply_paywall",
    "apply_related_click",
    "stale_pitch_direct",
})
_SOURCES = frozenset({
    "foryou",
    "directory",
    "related",
    "deeplink",
    "credits_chip",
    "meter",
    "card_credits",
    "done_last_credit",
    "submit_402",
    "ugc_jobs",
    "stale_application",
})


def _clean_source(raw):
    value = str(raw or "").strip().lower()[:32]
    return value if value in _SOURCES else (value or None)


def _record_event(cursor, creator_id, event, brand_id=None, source=None, meta=None):
    cursor.execute(
        """
        INSERT INTO brand_pr_events (creator_id, brand_id, event, source, meta)
        VALUES (%s, %s, %s, %s, %s)
        """,
        (creator_id, brand_id, event, _clean_source(source), Json(meta or {})),
    )


def _shipping_from_payload(shipping):
    """Return (address, error). Same rules for gifted applies and direct pitches."""
    shipping = shipping if isinstance(shipping, dict) else {}
    full_name = (shipping.get("full_name") or "").strip()
    line1 = (shipping.get("address_line1") or "").strip()
    zip_code = (shipping.get("zip") or shipping.get("postal_code") or "").strip()
    city = (shipping.get("city") or "").strip()
    state = (shipping.get("state") or shipping.get("region") or "").strip()
    country = (shipping.get("country") or "").strip()
    phone = (shipping.get("phone") or "").strip()
    phone_digits = "".join(ch for ch in phone if ch.isdigit())

    if len(full_name) < 2 or not line1 or not zip_code or not city or not state or not country:
        return None, "Add a complete shipping address."
    if len(phone_digits) < 8:
        return None, "Add a phone number so the courier can reach you."

    from social_verification_routes import country_value_is_restricted

    if country_value_is_restricted(country):
        return None, "We can only ship to countries Newcollab serves."
    return {
        "full_name": full_name[:120],
        "address_line1": line1[:200],
        "address_line2": (shipping.get("address_line2") or "").strip()[:200],
        "city": city[:80],
        "state": state[:80],
        "zip": zip_code[:20],
        "country": country[:80],
        "phone": phone[:40],
    }, None


def _save_shipping(cursor, creator_id, addr):
    cursor.execute("SELECT shipping_address FROM creators WHERE id = %s", (creator_id,))
    existing = _parse_addr((cursor.fetchone() or {}).get("shipping_address"))
    existing.update(addr)
    cursor.execute(
        "UPDATE creators SET shipping_address = %s WHERE id = %s",
        (Json(existing), creator_id),
    )


def _parse_addr(raw):
    if not raw:
        return {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            return {}
    return raw if isinstance(raw, dict) else {}


def _tiktok_id(url):
    if not url:
        return None
    m = _TIKTOK_ID_RE.search(str(url))
    return m.group(1) if m else None


def _ig_code(url):
    if not url:
        return None
    m = _IG_CODE_RE.search(str(url))
    return m.group(1) if m else None


_TT_POST_RE = re.compile(r"tiktok\.com/@([\w.]+)/(?:video|photo)/\d+", re.I)
_POST_HOSTS = ("tiktok.com", "www.tiktok.com", "m.tiktok.com", "instagram.com", "www.instagram.com",
               "youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be")


def post_link_error(post_url, own_tiktok=""):
    """Why a picked post can't go to the brand, or None. Pasted links must be the creator's own TikTok/IG posts."""
    from urllib.parse import urlparse

    try:
        parsed = urlparse(str(post_url or "").strip())
    except Exception:
        return "That link doesn't look like a TikTok or Instagram post."
    if parsed.scheme not in ("https", "http") or (parsed.netloc or "").lower() not in _POST_HOSTS:
        return "Only TikTok, Instagram or YouTube posts can be sent to the brand."
    m = _TT_POST_RE.search(str(post_url))
    own = str(own_tiktok or "").strip().lstrip("@").lower()
    if m and own and m.group(1).lower() != own:
        return f"That TikTok is from @{m.group(1)}, not your account @{own}. Pick posts from your own profile."
    return None


def _own_tiktok_handle(cursor, creator_id):
    try:
        cursor.execute(
            """SELECT d.handle, d.primary_platform FROM creators c
               JOIN creator_profile_data d ON d.user_id = c.user_id WHERE c.id = %s""",
            (creator_id,),
        )
        row = cursor.fetchone() or {}
        if str(row.get("primary_platform") or "").lower() == "tiktok":
            return row.get("handle") or ""
    except Exception:
        cursor.connection.rollback()
    return ""


def _proxy_thumb(url, post_url=None):
    try:
        from media_proxy_routes import post_preview_url, to_proxied_media_url

        if not url:
            return post_preview_url(post_url)
        return to_proxied_media_url(url, post_url=post_url) or url
    except Exception:
        return url or ""


def _normalize_examples(raw, default_handle=None):
    items = []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            raw = []
    if not isinstance(raw, list):
        return items
    for item in raw[:6]:
        if isinstance(item, str):
            url = item
            title = "Previous PR"
            handle = default_handle or ""
            thumb = ""
            platform = ""
            raw_id = None
        elif isinstance(item, dict):
            url = item.get("url") or item.get("post_url") or ""
            title = item.get("title") or "Previous PR"
            handle = item.get("handle") or default_handle or ""
            thumb = item.get("thumbnail_url") or item.get("thumb") or ""
            platform = (item.get("platform") or "").lower()
            raw_id = item.get("id")
        else:
            continue
        tiktok_id = None
        if str(raw_id or "").isdigit() and len(str(raw_id)) >= 8:
            tiktok_id = str(raw_id)
        tiktok_id = tiktok_id or _tiktok_id(url)
        ig_id = None
        if not tiktok_id:
            if raw_id and not str(raw_id).isdigit():
                ig_id = str(raw_id)
            else:
                ig_id = _ig_code(url)
        if tiktok_id:
            platform = "tiktok"
            url = url or f"https://www.tiktok.com/player/v1/{tiktok_id}"
            example_id = tiktok_id
        elif url or ig_id:
            platform = platform or "instagram"
            example_id = str(ig_id or raw_id or url)
            if not url and ig_id:
                url = f"https://www.instagram.com/p/{ig_id}/"
        else:
            continue
        items.append(
            {
                "id": example_id,
                "platform": platform,
                "url": url,
                "thumbnail_url": _proxy_thumb(thumb, url),
                "title": title,
                "handle": handle or "",
            }
        )
    return items


def _parse_social(raw):
    if not raw:
        return None
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            return None
    if not isinstance(raw, dict):
        return None
    try:
        followers = int(raw.get("followers") or 0)
    except (TypeError, ValueError):
        followers = 0
    handle = str(raw.get("handle") or "").lstrip("@").strip()
    bio = str(raw.get("bio") or "").strip()
    if followers <= 0 and not handle and not bio:
        return None
    return {
        "platform": str(raw.get("platform") or "").lower()[:16],
        "handle": handle,
        "nickname": str(raw.get("nickname") or "")[:80],
        "followers": followers,
        "following": _safe_int(raw.get("following")),
        "likes": _safe_int(raw.get("likes")),
        "posts": _safe_int(raw.get("posts")),
        "bio": bio[:280],
        "verified": bool(raw.get("verified")),
        "avatar_url": str(raw.get("avatar_url") or raw.get("avatarUrl") or "")[:500],
    }


def _safe_int(value):
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _has_social_handles(brand):
    return bool(
        str(brand.get("tiktok_handle") or brand.get("tiktok") or "").strip()
        or str(brand.get("instagram_handle") or brand.get("instagram") or "").strip()
    )


def _media_pending(brand, examples, social):
    if not _has_social_handles(brand):
        return False
    has_examples = bool(examples)
    has_stats = bool(social and _safe_int(social.get("followers")) > 0)
    return not has_examples or not has_stats


_ENRICH_LOCKS = {}
_ENRICH_LOCKS_GUARD = threading.Lock()


def _enrich_lock(brand_id):
    with _ENRICH_LOCKS_GUARD:
        lock = _ENRICH_LOCKS.get(brand_id)
        if lock is None:
            lock = threading.Lock()
            _ENRICH_LOCKS[brand_id] = lock
        return lock


def _enrich_brand_media(brand):
    """Scrape examples + social stats and persist. Own DB connection. Never invents counts."""
    brand_id = brand.get("id")
    if not brand_id:
        return [], None
    from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout
    from services.pr_example_enricher import (
        collect_examples_and_social,
        collect_social_overview,
        social_overview_usable,
    )
    from psycopg2.extras import Json as PgJson

    examples = _normalize_examples(
        brand.get("pr_example_posts"),
        brand.get("tiktok_handle") or brand.get("instagram_handle"),
    )
    social = _parse_social(brand.get("pr_social_profile"))
    need_examples = not examples
    need_social = not social or not (social.get("followers") or 0)
    if not need_examples and not need_social:
        return examples, social

    scraped_examples = []
    scraped_social = None
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            if need_examples:
                fut = pool.submit(
                    collect_examples_and_social,
                    brand.get("instagram_handle"),
                    brand.get("tiktok_handle"),
                    3,
                )
            else:
                fut = pool.submit(
                    collect_social_overview,
                    brand.get("tiktok_handle"),
                    brand.get("instagram_handle"),
                )
            try:
                scraped = fut.result(timeout=8)
            except FuturesTimeout:
                scraped = ([], None) if need_examples else None
        if need_examples:
            scraped_examples, scraped_social = scraped or ([], None)
        else:
            scraped_social = scraped
    except Exception as enrich_err:
        print(f"[brand-apply] media enrich scrape skipped: {enrich_err}")
        return examples, social

    parsed_social = _parse_social(scraped_social)
    conn = get_db_connection()
    cursor = conn.cursor(cursor_factory=RealDictCursor)
    try:
        if scraped_examples:
            cursor.execute(
                "UPDATE pr_brands SET pr_example_posts = %s WHERE id = %s",
                (PgJson(scraped_examples), brand_id),
            )
            examples = _normalize_examples(
                scraped_examples,
                brand.get("tiktok_handle") or brand.get("instagram_handle"),
            )
        if parsed_social and (social_overview_usable(parsed_social) or parsed_social.get("bio")):
            cursor.execute(
                "UPDATE pr_brands SET pr_social_profile = %s WHERE id = %s",
                (PgJson(parsed_social), brand_id),
            )
            social = parsed_social
        if scraped_examples or parsed_social:
            conn.commit()
    except Exception as save_err:
        print(f"[brand-apply] media enrich save skipped: {save_err}")
        try:
            conn.rollback()
        except Exception:
            pass
    finally:
        cursor.close()
        conn.close()
    return examples, social


def _brand_card(row):
    if not row:
        return None
    value = row.get("avg_product_value") or row.get("price_point")
    try:
        value = int(value) if value is not None else None
    except (TypeError, ValueError):
        value = None
    regions = row.get("regions") or []
    if isinstance(regions, str):
        try:
            regions = json.loads(regions)
        except Exception:
            regions = [regions] if regions else []
    platforms = row.get("platforms") or []
    if isinstance(platforms, str):
        try:
            platforms = json.loads(platforms)
        except Exception:
            platforms = [platforms] if platforms else []
    niches = row.get("niches") or []
    if isinstance(niches, str):
        try:
            niches = json.loads(niches)
        except Exception:
            niches = [niches] if niches else []
    return convert_decimals(
        {
            "id": row.get("id"),
            "slug": row.get("slug"),
            "name": row.get("brand_name") or row.get("name"),
            "logo": row.get("logo_url") or row.get("logo"),
            "cover": row.get("cover_image_url") or row.get("coverImage") or row.get("cover"),
            "website": row.get("website"),
            "category": row.get("category"),
            "description": row.get("description"),
            "hero_product": row.get("hero_product"),
            "min_followers": row.get("min_followers") or 0,
            "micro_friendly": bool(row.get("micro_friendly")),
            "regions": regions if isinstance(regions, list) else [],
            "platforms": platforms if isinstance(platforms, list) else [],
            "niches": niches if isinstance(niches, list) else [],
            "collaboration_type": row.get("collaboration_type") or "gifted",
            "estimated_value": value,
            "match_score": row.get("match_score"),
            "has_application_form": bool(row.get("has_application_form")),
            "has_email_contact": bool(row.get("has_email_contact")),
            "response_rate": row.get("response_rate"),
            "avg_response_time": row.get("avg_response_time_days") or row.get("avg_response_time"),
            "instagram": row.get("instagram_handle") or row.get("instagram"),
            "tiktok": row.get("tiktok_handle") or row.get("tiktok"),
            "social": _parse_social(row.get("pr_social_profile") or row.get("social")),
        }
    )


@brand_apply_bp.route("/applications", methods=["GET"])
def list_applications():
    creator_id = get_creator_id_from_session()
    if not creator_id:
        return jsonify({"success": False, "error": "Not authenticated"}), 401

    conn = get_db_connection()
    cursor = conn.cursor(cursor_factory=RealDictCursor)
    try:
        _ensure_schema(cursor, conn)
        from services.roster_delivery import (
            brief_public,
            brief_select_sql,
            delivered_public,
            delivery_select_sql,
        )

        cursor.execute(
            f"""
            SELECT
                a.id AS application_id,
                a.brand_id,
                a.status,
                a.source,
                a.applied_at,
                (COALESCE(a.status, 'review') = 'review'
                 AND a.applied_at < NOW() - make_interval(days => %s)) AS stale,
                a.selected_posts,
                a.shipped_at,
                to_jsonb(a) ->> 'variant_answer' AS variant_answer,
                {delivery_select_sql(cursor)},
                camp.sku_note,
                {brief_select_sql(cursor)},
                camp.status AS campaign_status,
                b.slug, b.brand_name, b.logo_url, b.category, b.description,
                b.hero_product, b.min_followers, b.micro_friendly, b.regions,
                b.platforms, b.collaboration_type, b.avg_product_value,
                b.has_application_form, b.response_rate, b.price_point,
                b.application_form_url, b.instagram_handle, b.tiktok_handle,
                (b.contact_email IS NOT NULL AND TRIM(b.contact_email) != '') AS has_email_contact
            FROM brand_pr_applications a
            JOIN pr_brands b ON b.id = a.brand_id
            LEFT JOIN brand_pr_campaigns camp ON camp.id = a.campaign_id
            WHERE a.creator_id = %s AND COALESCE(a.status, 'review') <> 'hidden'
            ORDER BY a.applied_at DESC
            """,
            (STALE_APPLICATION_DAYS, creator_id),
        )
        rows = cursor.fetchall() or []
        apps = []
        for row in rows:
            card = _brand_card(row)
            card["id"] = row["brand_id"]
            card["application_id"] = row["application_id"]
            card["apply_status"] = row["status"] or "review"
            card["stale"] = bool(row.get("stale"))
            card["applied_at"] = row["applied_at"].isoformat() if row.get("applied_at") else None
            card["source"] = row.get("source")
            if card["apply_status"] in ("ships", "posted"):
                brief = brief_public(row.get("brief"))
                card["pick"] = {
                    "product": row.get("sku_note") or row.get("hero_product") or "",
                    "shipped": bool(row.get("shipped_at")) or row.get("campaign_status") == "shipped",
                    "delivered": delivered_public(row),
                    "brief": brief,
                    "variant_question": (brief or {}).get("variant_question") or "",
                    "variant_answer": row.get("variant_answer") or "",
                }
            apps.append(card)
        try:  # unread brand messages per pick
            from services.roster_messages import unread_counts

            unread = unread_counts(conn, [c["application_id"] for c in apps if c.get("pick")], "creator")
            for c in apps:
                if c.get("pick"):
                    c["pick"]["unread_messages"] = unread.get(c["application_id"], 0)
        except Exception:
            conn.rollback()
        return jsonify({"success": True, "applications": apps})
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        print(f"[brand-apply] list error: {e}")
        traceback.print_exc()
        return jsonify({"success": False, "error": str(e)}), 500
    finally:
        cursor.close()
        conn.close()


@brand_apply_bp.route("/applications/<int:application_id>/deliver", methods=["POST"])
def deliver_application_content(application_id):
    """Picked creator submits their organic post + raw UGC links for the brand."""
    creator_id = get_creator_id_from_session()
    if not creator_id:
        return jsonify({"success": False, "error": "Not authenticated"}), 401
    data = request.get_json(silent=True) or {}

    from services.roster_delivery import (
        deliver_content,
        ensure_delivery_columns,
        notify_brand_content_ready,
    )

    conn = get_db_connection()
    cursor = conn.cursor(cursor_factory=RealDictCursor)
    try:
        if not ensure_delivery_columns(cursor, conn):
            return jsonify({"success": False, "error": "Try again in a minute."}), 503
        result, error = deliver_content(
            cursor,
            creator_id=creator_id,
            application_id=application_id,
            organic_url=data.get("organic_url"),
            ugc_url=data.get("ugc_url"),
            note=data.get("note"),
        )
        if error:
            conn.rollback()
            status = 404 if error == "Application not found" else 400
            return jsonify({"success": False, "error": error}), status
        conn.commit()
        if result["first"]:
            try:
                notify_brand_content_ready(cursor, conn, application_id)
            except Exception:
                conn.rollback()
                traceback.print_exc()
        return jsonify({"success": True, "status": "posted", "delivered": result["content"]})
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        print(f"[brand-apply] deliver error: {e}")
        traceback.print_exc()
        return jsonify({"success": False, "error": "Could not save your content"}), 500
    finally:
        cursor.close()
        conn.close()


@brand_apply_bp.route("/applications/<int:application_id>/variant", methods=["POST"])
def answer_application_variant(application_id):
    """Picked creator answers the brand's size / shade / variant question from the brief."""
    creator_id = get_creator_id_from_session()
    if not creator_id:
        return jsonify({"success": False, "error": "Not authenticated"}), 401
    data = request.get_json(silent=True) or {}
    from services.roster_delivery import ensure_delivery_columns, save_variant_answer

    conn = get_db_connection()
    cursor = conn.cursor(cursor_factory=RealDictCursor)
    try:
        if not ensure_delivery_columns(cursor, conn):
            return jsonify({"success": False, "error": "Try again in a minute."}), 503
        answer, error = save_variant_answer(cursor, creator_id=creator_id, application_id=application_id,
                                            answer=data.get("answer"))
        if error:
            conn.rollback()
            return jsonify({"success": False, "error": error}), 404 if error == "Application not found" else 400
        conn.commit()
        return jsonify({"success": True, "variant_answer": answer})
    except Exception as e:
        conn.rollback()
        print(f"[brand-apply] variant error: {e}")
        return jsonify({"success": False, "error": "Could not save your answer"}), 500
    finally:
        cursor.close()
        conn.close()


@brand_apply_bp.route("/applications/<int:application_id>/messages", methods=["GET", "POST"])
def application_messages(application_id):
    """Creator side of the roster thread with the brand that picked them."""
    creator_id = get_creator_id_from_session()
    if not creator_id:
        return jsonify({"success": False, "error": "Not authenticated"}), 401
    from services.roster_messages import load_thread, notify_async, post_message, thread_context

    conn = get_db_connection()
    try:
        ctx = thread_context(conn, application_id)
        if not ctx or int(ctx["creator_id"]) != int(creator_id):
            return jsonify({"success": False, "error": "Application not found"}), 404
        if request.method == "POST":
            data = request.get_json(silent=True) or {}
            msg, error = post_message(conn, ctx, "creator", data.get("body"))
            if error:
                return jsonify({"success": False, "error": error}), 400
            notify_async(application_id, "creator", msg["id"])
            return jsonify({"success": True, "message": msg})
        return jsonify({"success": True, "open": ctx["open"], "messages": load_thread(conn, application_id, "creator")})
    except Exception as e:
        conn.rollback()
        print(f"[brand-apply] messages error: {e}")
        return jsonify({"success": False, "error": "Could not load messages"}), 500
    finally:
        conn.close()


@brand_apply_bp.route("/apply-pack/<int:brand_id>", methods=["GET"])
def get_apply_pack(brand_id):
    """Brand examples + creator posts + saved shipping, for the 3-step apply modal."""
    creator_id = get_creator_id_from_session()
    if not creator_id:
        return jsonify({"success": False, "error": "Not authenticated"}), 401

    conn = get_db_connection()
    cursor = conn.cursor(cursor_factory=RealDictCursor)
    try:
        _ensure_schema(cursor, conn)

        cursor.execute(
            """
            SELECT id, slug, brand_name, logo_url, cover_image_url, website, category,
                   description, hero_product, niches, min_followers, micro_friendly,
                   regions, platforms, collaboration_type, avg_product_value, price_point,
                   has_application_form, response_rate, avg_response_time_days,
                   pr_example_posts, pr_social_profile, application_form_url, instagram_handle, tiktok_handle,
                   (contact_email IS NOT NULL AND TRIM(contact_email) != '') AS has_email_contact
            FROM pr_brands
            WHERE id = %s AND COALESCE(status, 'published') = 'published'
            """,
            (brand_id,),
        )
        brand = cursor.fetchone()
        if not brand:
            return jsonify({"success": False, "error": "Brand not found"}), 404

        cursor.execute(
            "SELECT shipping_address FROM creators WHERE id = %s",
            (creator_id,),
        )
        ship_row = cursor.fetchone() or {}
        shipping = _parse_addr(ship_row.get("shipping_address"))

        cursor.execute(
            """
            SELECT status FROM brand_pr_applications
            WHERE creator_id = %s AND brand_id = %s
            """,
            (creator_id, brand_id),
        )
        existing = cursor.fetchone()

        from pr_crm_routes import _live_pitch_posts

        cursor.execute("SELECT user_id FROM creators WHERE id = %s", (creator_id,))
        user_row = cursor.fetchone() or {}
        posts = _live_pitch_posts(cursor, user_row.get("user_id"))

        examples = _normalize_examples(
            brand.get("pr_example_posts"),
            brand.get("tiktok_handle") or brand.get("instagram_handle"),
        )
        social = _parse_social(brand.get("pr_social_profile"))
        media_pending = _media_pending(brand, examples, social)

        from services.apply_transparency import fetch_apply_transparency
        try:
            transparency = fetch_apply_transparency(cursor, brand_id)
        except Exception as stats_err:
            print(f"[brand-apply] pack transparency skipped: {stats_err}")
            transparency = None

        card = _brand_card(brand)
        if card is not None and social:
            card["social"] = social

        return jsonify(
            {
                "success": True,
                "brand": card,
                "social": social,
                "examples": examples,
                "posts": posts or [],
                "shipping": shipping,
                "already_applied": bool(existing) and existing["status"] != "confirm",
                "apply_status": existing["status"] if existing else None,
                "media_pending": media_pending,
                "transparency": transparency,
            }
        )
    except Exception as e:
        print(f"[brand-apply] pack error: {e}")
        traceback.print_exc()
        return jsonify({"success": False, "error": str(e)}), 500
    finally:
        cursor.close()
        conn.close()


@brand_apply_bp.route("/apply-pack/<int:brand_id>/media", methods=["GET"])
def get_apply_pack_media(brand_id):
    """Slow path: scrape + cache last-PR examples and social stats. Step 1 does not wait on this."""
    creator_id = get_creator_id_from_session()
    if not creator_id:
        return jsonify({"success": False, "error": "Not authenticated"}), 401

    with _enrich_lock(brand_id):
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        try:
            _ensure_schema(cursor, conn)
            cursor.execute(
                """
                SELECT id, instagram_handle, tiktok_handle, pr_example_posts, pr_social_profile
                FROM pr_brands
                WHERE id = %s AND COALESCE(status, 'published') = 'published'
                """,
                (brand_id,),
            )
            brand = cursor.fetchone()
        finally:
            cursor.close()
            conn.close()
        if not brand:
            return jsonify({"success": False, "error": "Brand not found"}), 404
        examples, social = _enrich_brand_media(dict(brand))

    return jsonify(
        {
            "success": True,
            "examples": examples or [],
            "social": social,
            "media_pending": False,
        }
    )


@brand_apply_bp.route("/brands/<int:brand_id>/pitch-prep", methods=["POST"])
def pitch_prep(brand_id):
    """Brands without a live roster: same 3 steps, then Polly writes a direct pitch. No credit spent here."""
    from services.polly import clean_sample_posts

    creator_id = get_creator_id_from_session()
    if not creator_id:
        return jsonify({"success": False, "error": "Not authenticated"}), 401

    payload = request.get_json() or {}
    samples = clean_sample_posts(payload.get("selected_posts"))
    if len(samples) != 3:
        return jsonify({"success": False, "error": "Select 3 posts to continue."}), 400
    # A direct pitch needs no address (the pitch only names the creator's city/country, already on file), so the
    # Brands flow no longer asks for one. An address sent anyway is still validated and saved.
    addr, ship_error = (None, None)
    if payload.get("shipping"):
        addr, ship_error = _shipping_from_payload(payload.get("shipping"))
    if ship_error:
        return jsonify({"success": False, "error": ship_error}), 400

    conn = get_db_connection()
    cursor = conn.cursor(cursor_factory=RealDictCursor)
    try:
        _ensure_schema(cursor, conn)
        cursor.execute(
            "SELECT id, brand_name FROM pr_brands WHERE id = %s AND COALESCE(status, 'published') = 'published'",
            (brand_id,),
        )
        brand = cursor.fetchone()
        if not brand:
            return jsonify({"success": False, "error": "Brand not found"}), 404
        if addr and payload.get("save_shipping", True):
            _save_shipping(cursor, creator_id, addr)
        _record_event(cursor, creator_id, "pitch_prepped", brand_id=brand_id,
                      source=payload.get("source"), meta={"posts": len(samples)})
        conn.commit()
        return jsonify({
            "success": True,
            "brand_id": brand["id"],
            "brand_name": brand.get("brand_name") or "",
            "sample_posts": samples,
        })
    except Exception as e:
        conn.rollback()
        print(f"[brand-apply] pitch-prep error: {e}")
        traceback.print_exc()
        return jsonify({"success": False, "error": "Could not save. Try again."}), 500
    finally:
        cursor.close()
        conn.close()


@brand_apply_bp.route("/brands/<int:brand_id>/apply", methods=["POST"])
def submit_apply(brand_id):
    creator_id = get_creator_id_from_session()
    if not creator_id:
        return jsonify({"success": False, "error": "Not authenticated"}), 401
    try:
        from services.verification import VERIFICATION_REQUIRED, is_unverified
        _vconn = get_db_connection()
        try:
            if is_unverified(_vconn, creator_id):
                return jsonify(VERIFICATION_REQUIRED), 403
        finally:
            _vconn.close()
    except Exception as _verr:
        print(f"[verification] apply gate skipped: {_verr}")

    payload = request.get_json() or {}
    posts = payload.get("selected_posts") or []
    shipping = payload.get("shipping") or {}
    agreed = bool(payload.get("agreed"))
    save_shipping = payload.get("save_shipping", True)

    if not agreed:
        return jsonify({"success": False, "error": "Agree to the gifted terms and 6-month UGC usage to apply."}), 400
    if not isinstance(posts, list) or len(posts) != 3:
        return jsonify({"success": False, "error": "Select 3 posts to continue."}), 400

    addr, ship_error = _shipping_from_payload(shipping)
    if ship_error:
        return jsonify({"success": False, "error": ship_error}), 400

    selected = []
    try:
        from media_proxy_routes import to_proxied_media_url
    except Exception:
        to_proxied_media_url = lambda url, **_: url or ""
    for p in posts[:3]:
        if isinstance(p, str):
            item = {"post_url": p, "thumbnail_url": ""}
        elif isinstance(p, dict) and (p.get("post_url") or p.get("url")):
            item = {
                "post_url": p.get("post_url") or p.get("url"),
                "thumbnail_url": p.get("thumbnail_url") or "",
            }
        else:
            continue
        item["thumbnail_url"] = to_proxied_media_url(
            item.get("thumbnail_url") or "", post_url=item.get("post_url")
        )
        selected.append(item)
    if len(selected) != 3:
        return jsonify({"success": False, "error": "Select 3 posts to continue."}), 400

    conn = get_db_connection()
    cursor = conn.cursor(cursor_factory=RealDictCursor)
    try:
        _ensure_schema(cursor, conn)

        own_tiktok = _own_tiktok_handle(cursor, creator_id)
        for item in selected:
            bad = post_link_error(item.get("post_url"), own_tiktok)
            if bad:
                return jsonify({"success": False, "error": bad}), 400

        cursor.execute(
            """
            SELECT id, status FROM brand_pr_applications
            WHERE creator_id = %s AND brand_id = %s
            """,
            (creator_id, brand_id),
        )
        existing = cursor.fetchone()
        if existing and existing["status"] == "confirm":
            # Applied on the old listing: this apply confirms it (posts, address, terms). No credit used.
            cursor.execute(
                """
                UPDATE brand_pr_applications
                SET status = 'review', selected_posts = %s, shipping_address = %s, agreed_at = NOW(), updated_at = NOW()
                WHERE id = %s AND status = 'confirm'
                RETURNING id, status, applied_at
                """,
                (Json(selected), Json(addr), existing["id"]),
            )
            app_row = cursor.fetchone()
            if save_shipping:
                _save_shipping(cursor, creator_id, addr)
            _record_event(cursor, creator_id, "apply_confirmed", brand_id=brand_id, source=payload.get("source"),
                          meta={"application_id": existing["id"]})
            conn.commit()
            return jsonify({
                "success": True,
                "application_id": app_row["id"],
                "status": app_row["status"],
                "applied_at": app_row["applied_at"].isoformat() if app_row.get("applied_at") else None,
                "confirmed": True,
                "quota": get_creator_unlock_balance(creator_id),
            })
        if existing and existing["status"] != "hidden":
            return jsonify({"success": False, "error": "Already applied", "already_applied": True}), 409

        from services.gifting_confirmed import ensure_columns as _gifting_cols, takes_box_requests
        _gifting_cols(cursor)
        if not takes_box_requests(cursor, brand_id):
            # No list on our side: nobody would read the request. Pitch them instead (cold outreach).
            return jsonify({"success": False, "needs_pitch": True,
                            "error": "This brand doesn't take requests here yet. Pitch them instead."}), 409

        cursor.execute(
            "SELECT id FROM pr_brands WHERE id = %s AND COALESCE(status, 'published') = 'published'",
            (brand_id,),
        )
        if not cursor.fetchone():
            return jsonify({"success": False, "error": "Brand not found"}), 404

        from services.roster_delivery import overdue_delivery

        late = overdue_delivery(cursor, creator_id)
        if late:
            _record_event(cursor, creator_id, "apply_blocked_overdue", brand_id=brand_id,
                          source=payload.get("source"), meta={"overdue_application_id": late["application_id"]})
            conn.commit()
            return jsonify({
                "success": False,
                "overdue_delivery": True,
                "overdue_application_id": late["application_id"],
                "error": f"Submit your {late.get('brand_name') or 'last'} content first. "
                         "New gifted applications reopen as soon as you do.",
            }), 403

        unlock = attempt_unlock(creator_id, brand_id, conn=conn)
        if unlock.get("status") == "paywall":
            _record_event(
                cursor,
                creator_id,
                "apply_paywall",
                brand_id=brand_id,
                source=payload.get("source"),
                meta={"reason": "submit_402"},
            )
            conn.commit()
            return (
                jsonify(
                    {
                        "success": False,
                        "paywall": True,
                        "error": "No credits left this month",
                        "remaining": 0,
                        "reset_at": unlock.get("reset_at"),
                    }
                ),
                402,
            )
        if unlock.get("status") == "error":
            return jsonify({"success": False, "error": unlock.get("error") or "Unlock failed"}), 400

        if existing:  # an old request we took off their list: reuse its row
            cursor.execute("DELETE FROM brand_pr_applications WHERE id = %s AND status = 'hidden'", (existing["id"],))
        cursor.execute(
            """
            INSERT INTO brand_pr_applications
                (creator_id, brand_id, status, selected_posts, shipping_address, source, agreed_at, applied_at, updated_at)
            VALUES (%s, %s, 'review', %s, %s, %s, NOW(), NOW(), NOW())
            RETURNING id, status, applied_at
            """,
            (creator_id, brand_id, Json(selected), Json(addr), _clean_source(payload.get("source"))),
        )
        app_row = cursor.fetchone()
        try:
            from brand_pr_roster_routes import maybe_mint_roster_for_brand
            maybe_mint_roster_for_brand(cursor, brand_id)
        except Exception as mint_err:
            print(f"[brand-apply] roster mint skipped: {mint_err}")

        if save_shipping:
            _save_shipping(cursor, creator_id, addr)

        _record_event(
            cursor,
            creator_id,
            "apply_submitted",
            brand_id=brand_id,
            source=payload.get("source"),
            meta={"application_id": app_row["id"]},
        )
        from services.apply_transparency import fetch_apply_transparency, resolve_apply_transparency
        try:
            transparency = fetch_apply_transparency(cursor, brand_id)
        except Exception as stats_err:
            print(f"[brand-apply] transparency skipped: {stats_err}")
            transparency = resolve_apply_transparency({"applicants": 1, "in_review": 1})
        conn.commit()
        try:
            from services.polly_tracker import record_campaign_applied
            cursor.execute(
                "SELECT brand_name FROM pr_brands WHERE id = %s",
                (brand_id,),
            )
            brand_row = cursor.fetchone() or {}
            record_campaign_applied(
                conn,
                creator_id,
                {
                    "id": brand_id,
                    "name": brand_row.get("brand_name"),
                    "application_id": app_row["id"],
                },
            )
        except Exception as track_err:
            print(f"[brand-apply] timeline log skipped: {track_err}")
        balance = get_creator_unlock_balance(creator_id)
        return jsonify(
            {
                "success": True,
                "application_id": app_row["id"],
                "status": app_row["status"],
                "applied_at": app_row["applied_at"].isoformat() if app_row.get("applied_at") else None,
                "source": _clean_source(payload.get("source")),
                "unlock": unlock,
                "quota": balance,
                "transparency": transparency,
            }
        )
    except Exception as e:
        conn.rollback()
        print(f"[brand-apply] submit error: {e}")
        traceback.print_exc()
        return jsonify({"success": False, "error": str(e)}), 500
    finally:
        cursor.close()
        conn.close()


@brand_apply_bp.route("/feed", methods=["GET"])
def brand_feed():
    """Brands tab "For you": TikTok posts of creators a brand gifted or paid, plus directory brands."""
    creator_id = get_creator_id_from_session()
    if not creator_id:
        return jsonify({"success": False, "error": "Not authenticated"}), 401
    from services.brand_feed import build, next_page
    conn = get_db_connection()
    try:
        if request.args.get("v") == "2":
            # Fresh, endless feed: unseen posts first, a new order every visit, pages that never repeat.
            exclude = [k for k in (request.args.get("exclude") or "").split(",") if k][:240]
            try:
                size = max(4, min(int(request.args.get("size") or 12), 24))
            except ValueError:
                size = 12
            data = next_page(conn, creator_id, request.args.get("niche"), exclude, size=size)
        else:
            data = build(conn, creator_id, request.args.get("niche"))
        return jsonify({"success": True, **data})
    except Exception as err:
        conn.rollback()
        print(f"[brand-feed] failed creator={creator_id}: {err}")
        traceback.print_exc()
        return jsonify({"success": False, "error": "Feed did not load"}), 500
    finally:
        conn.close()


def autopilot_marks(conn, creator_id, brand_ids):
    """{brand_id: {status: scheduled|sent, at}} for brands on screen that the creator's autopilot already has, so
    the home can flag them (Pro creators thought the assistant had missed brands it had lined up)."""
    ids = [int(b) for b in brand_ids or [] if str(b).isdigit()]
    if not ids:
        return {}
    try:
        cur = conn.cursor()
        cur.execute("""SELECT DISTINCT ON (brand_id) brand_id, status, scheduled_for, sent_at
                       FROM polly_autopilot_queue
                       WHERE creator_id = %s AND brand_id = ANY(%s) AND status IN ('draft', 'approved', 'sent')
                       ORDER BY brand_id, (status = 'sent') DESC, id DESC""", (creator_id, ids))
        out = {}
        for bid, status, scheduled_for, sent_at in cur.fetchall():
            sent = status == "sent"
            when = sent_at if sent else scheduled_for
            out[str(bid)] = {"status": "sent" if sent else "scheduled",
                             "at": when.isoformat() if hasattr(when, "isoformat") else None}
        return out
    except Exception as err:  # noqa: BLE001
        print(f"[brand-matches] autopilot marks skipped creator={creator_id}: {err}")
        conn.rollback()
        return {}


def _unsent_pitches(conn, creator_id):
    """Brands with a pitch written but not sent (it holds a free credit): the home shows them first."""
    try:
        from services.unlock_quota import pending_send_ids
        cur = conn.cursor()
        ids = sorted(pending_send_ids(cur, creator_id))
        if not ids:
            return []
        cur.execute("SELECT id, brand_name, logo_url FROM pr_brands WHERE id = ANY(%s)", (ids,))
        rows = {int(r[0]): r for r in cur.fetchall()}
        return [{"id": i, "name": rows[i][1], "logo_url": rows[i][2]} for i in ids if i in rows]
    except Exception as err:  # noqa: BLE001
        print(f"[brand-matches] unsent pitches skipped creator={creator_id}: {err}")
        conn.rollback()
        return []


@brand_apply_bp.route("/matches", methods=["GET"])
def brand_matches():
    """Creator home: brand cards, each with up to 3 example posts of creators the brand gifted or paid."""
    creator_id = get_creator_id_from_session()
    if not creator_id:
        return jsonify({"success": False, "error": "Not authenticated"}), 401
    from services.brand_feed import matches
    exclude = [b for b in (request.args.get("exclude") or "").split(",") if b.strip().isdigit()][:240]
    try:
        size = int(request.args.get("size") or 12)
    except ValueError:
        size = 12
    conn = get_db_connection()
    try:
        data = matches(conn, creator_id, request.args.get("niche"), exclude, size=size)
        data["waiting"] = _unsent_pitches(conn, creator_id)
        data["autopilot"] = autopilot_marks(conn, creator_id, [c["brand"]["id"] for c in data.get("brands") or []])
        return jsonify({"success": True, **data})
    except Exception as err:
        conn.rollback()
        print(f"[brand-matches] failed creator={creator_id}: {err}")
        traceback.print_exc()
        return jsonify({"success": False, "error": "Matches did not load"}), 500
    finally:
        conn.close()


@brand_apply_bp.route("/feed/seen", methods=["POST"])
def brand_feed_seen():
    """Cards the creator actually viewed in the For you feed, so the next visit leads with what's new to them."""
    creator_id = get_creator_id_from_session()
    if not creator_id:
        return jsonify({"success": False, "error": "Not authenticated"}), 401
    from services.brand_feed import mark_seen
    keys = (request.get_json(silent=True) or {}).get("keys") or []
    conn = get_db_connection()
    try:
        n = mark_seen(conn, creator_id, keys if isinstance(keys, list) else [])
        return jsonify({"success": True, "saved": n})
    except Exception as err:
        conn.rollback()
        print(f"[brand-feed] seen failed creator={creator_id}: {err}")
        return jsonify({"success": False}), 200
    finally:
        conn.close()


@brand_apply_bp.route("/targets", methods=["GET"])
def brand_targets_list():
    """Brand ids the creator saved (Directory and Matches show them as saved after a reload)."""
    creator_id = get_creator_id_from_session()
    if not creator_id:
        return jsonify({"success": False, "error": "Not authenticated"}), 401
    from services.brand_feed import ensure_targets
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        ensure_targets(cur)
        cur.execute("SELECT brand_id FROM creator_brand_targets WHERE creator_id = %s", (creator_id,))
        return jsonify({"success": True, "ids": [int(r[0]) for r in cur.fetchall()]})
    finally:
        conn.close()


@brand_apply_bp.route("/targets/<int:brand_id>", methods=["POST", "DELETE"])
def brand_target(brand_id):
    """Save (POST) or drop (DELETE) a brand on the creator's targets. Autopilot pitches targets first."""
    creator_id = get_creator_id_from_session()
    if not creator_id:
        return jsonify({"success": False, "error": "Not authenticated"}), 401
    from services.brand_feed import set_target
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        cur.execute("SELECT 1 FROM pr_brands WHERE id = %s AND COALESCE(status, 'published') = 'published'",
                    (brand_id,))
        if not cur.fetchone():
            return jsonify({"success": False, "error": "Brand not found"}), 404
        source = ((request.get_json(silent=True) or {}).get("source") or "feed")
        count = set_target(conn, creator_id, brand_id, request.method == "POST", source=str(source))
        return jsonify({"success": True, "targeted": request.method == "POST", "targets": count})
    finally:
        conn.close()


@brand_apply_bp.route("/related/<int:brand_id>", methods=["GET"])
def related_brands(brand_id):
    creator_id = get_creator_id_from_session()
    if not creator_id:
        return jsonify({"success": False, "error": "Not authenticated"}), 401

    conn = get_db_connection()
    cursor = conn.cursor(cursor_factory=RealDictCursor)
    try:
        _ensure_schema(cursor, conn)
        cursor.execute(
            """
            SELECT category, micro_friendly
            FROM pr_brands
            WHERE id = %s AND COALESCE(status, 'published') = 'published'
            """,
            (brand_id,),
        )
        seed = cursor.fetchone()
        if not seed:
            return jsonify({"success": False, "error": "Brand not found"}), 404

        from services.brand_reply_signal import annotate, id_sets, load_stats
        reply_ids = id_sets(cursor)
        cursor.execute(
            """
            SELECT
                b.id, b.slug, b.brand_name, b.logo_url, b.cover_image_url, b.website,
                b.category, b.description, b.hero_product, b.niches, b.min_followers,
                b.micro_friendly, b.regions, b.platforms, b.collaboration_type,
                b.avg_product_value, b.price_point, b.has_application_form,
                b.response_rate, b.avg_response_time_days, b.instagram_handle,
                b.tiktok_handle,
                (b.contact_email IS NOT NULL AND TRIM(b.contact_email) != '') AS has_email_contact
            FROM pr_brands b
            WHERE COALESCE(b.status, 'published') = 'published'
              AND b.id <> %s
              AND NOT EXISTS (
                  SELECT 1 FROM brand_pr_applications a
                  WHERE a.creator_id = %s AND a.brand_id = b.id
              )
            ORDER BY
              CASE WHEN b.category IS NOT NULL AND b.category = %s THEN 0 ELSE 1 END,
              (b.id = ANY(%s)) DESC,
              (b.id = ANY(%s)) ASC,
              CASE WHEN b.micro_friendly = %s THEN 0 ELSE 1 END,
              b.id DESC
            LIMIT 6
            """,
            (
                brand_id, creator_id, seed.get("category"),
                reply_ids["replies"], reply_ids["cold"], bool(seed.get("micro_friendly")),
            ),
        )
        rows = annotate([dict(r) for r in (cursor.fetchall() or [])], load_stats(cursor))
        brands = []
        for row in rows:
            card = _brand_card(row)
            if row.get("reply_signal"):
                card["reply_signal"] = row["reply_signal"]
            brands.append(card)
        return jsonify({"success": True, "brands": brands})
    except Exception as e:
        print(f"[brand-apply] related error: {e}")
        traceback.print_exc()
        return jsonify({"success": False, "error": str(e)}), 500
    finally:
        cursor.close()
        conn.close()


@brand_apply_bp.route("/apply-events", methods=["POST"])
def record_apply_event():
    creator_id = get_creator_id_from_session()
    if not creator_id:
        return jsonify({"success": False, "error": "Not authenticated"}), 401

    payload = request.get_json() or {}
    event = str(payload.get("event") or "").strip()
    if event not in _CLIENT_EVENTS:
        return jsonify({"success": False, "error": "Unknown event"}), 400

    brand_id = payload.get("brand_id")
    try:
        brand_id = int(brand_id) if brand_id is not None else None
    except (TypeError, ValueError):
        brand_id = None

    conn = get_db_connection()
    cursor = conn.cursor(cursor_factory=RealDictCursor)
    try:
        _ensure_schema(cursor, conn)
        meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
        _record_event(
            cursor,
            creator_id,
            event,
            brand_id=brand_id,
            source=payload.get("source"),
            meta=meta,
        )
        conn.commit()
        return jsonify({"success": True})
    except Exception as e:
        conn.rollback()
        print(f"[brand-apply] event error: {e}")
        return jsonify({"success": False, "error": str(e)}), 500
    finally:
        cursor.close()
        conn.close()
