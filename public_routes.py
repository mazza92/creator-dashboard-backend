"""
Public Routes for SEO-Optimized Brand Directory
No authentication required - open to Google crawlers
"""

from flask import Blueprint, request, jsonify, Response
from psycopg2.extras import RealDictCursor
from datetime import date, datetime, timedelta
import hashlib
import hmac
import os
import psycopg2
import requests

from brand_stats_synthesis import (
    public_brand_stats,
    public_pitch_social_proof,
    resolve_brand_stats,
    resolve_pitch_social_proof,
)
from brand_categories import normalize_category, aggregate_category_counts, category_label
from services.public_brand_guard import scraper_rate_limit
from services.brand_seo import is_indexable, public_seo_fields
from services.roster_demand import ROSTER_DEMAND_JOIN, ROSTER_DEMAND_SELECT

public_bp = Blueprint('public', __name__, url_prefix='/api/public')


# ── Unsubscribe token helpers ─────────────────────────────────────────────────

def _unsub_secret():
    return os.getenv('JWT_SECRET_KEY', os.getenv('SECRET_KEY', 'fallback-secret'))


def make_unsubscribe_token(user_id):
    """Generate a short HMAC token for one-click unsubscribe links."""
    msg = f"unsub:{user_id}".encode()
    return hmac.new(_unsub_secret().encode(), msg, hashlib.sha256).hexdigest()[:32]


def verify_unsubscribe_token(user_id, token):
    expected = make_unsubscribe_token(user_id)
    return hmac.compare_digest(expected, token)


@public_bp.route('/unsubscribe', methods=['GET', 'POST'])
def unsubscribe():
    """
    One-click unsubscribe handler.
    Called by the link in every email footer: /api/public/unsubscribe?uid=<id>&token=<tok>
    Mail clients honouring List-Unsubscribe-Post (RFC 8058) POST to the same URL and
    expect a 2xx, not a redirect.
    Sets users.unsubscribed_at = NOW() so no future emails are sent.
    """
    user_id = request.args.get('uid')
    token = request.args.get('token')

    frontend_url = os.getenv('FRONTEND_URL', 'https://newcollab.co')

    if not user_id or not token:
        return jsonify({'error': 'Missing uid or token'}), 400

    if not verify_unsubscribe_token(user_id, token):
        return jsonify({'error': 'Invalid unsubscribe link'}), 403

    try:
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        cursor.execute("""
            UPDATE users
            SET unsubscribed_at = NOW()
            WHERE id = %s AND unsubscribed_at IS NULL
            RETURNING id, email
        """, (user_id,))
        row = cursor.fetchone()
        conn.commit()
        cursor.close()
        conn.close()

        if row:
            print(f"[unsubscribe] user {user_id} unsubscribed via {request.method}")
        else:
            print(f"[unsubscribe] user {user_id} already unsubscribed or not found")

        if request.method == 'POST':
            return jsonify({'ok': True}), 200

        # Redirect to a confirmation page on the frontend
        from flask import redirect
        return redirect(f"{frontend_url}/unsubscribed?status=ok", code=302)

    except Exception as e:
        print(f"[unsubscribe] error for user {user_id}: {e}")
        return jsonify({'error': 'Server error'}), 500


# ── End unsubscribe ───────────────────────────────────────────────────────────


# ── Email Open Tracking Pixel ─────────────────────────────────────────────────

# 1x1 transparent PNG
TRACKING_PIXEL = bytes([
    0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A, 0x00, 0x00, 0x00, 0x0D,
    0x49, 0x48, 0x44, 0x52, 0x00, 0x00, 0x00, 0x01, 0x00, 0x00, 0x00, 0x01,
    0x08, 0x06, 0x00, 0x00, 0x00, 0x1F, 0x15, 0xC4, 0x89, 0x00, 0x00, 0x00,
    0x0A, 0x49, 0x44, 0x41, 0x54, 0x78, 0x9C, 0x63, 0x00, 0x01, 0x00, 0x00,
    0x05, 0x00, 0x01, 0x0D, 0x0A, 0x2D, 0xB4, 0x00, 0x00, 0x00, 0x00, 0x49,
    0x45, 0x4E, 0x44, 0xAE, 0x42, 0x60, 0x82
])


@public_bp.route('/t/<token>.png', methods=['GET'])
def track_email_open(token):
    """
    Tracking pixel endpoint. When brand opens email containing this pixel,
    we log the open event on the creator's pipeline.
    """
    try:
        from app import get_db_connection
        conn = get_db_connection()
        cur = conn.cursor()

        # Update pipeline entry - mark as opened
        cur.execute("""
            UPDATE creator_pipeline
            SET email_opened = true,
                email_opened_at = COALESCE(email_opened_at, NOW()),
                email_open_count = COALESCE(email_open_count, 0) + 1,
                updated_at = NOW()
            WHERE tracking_token = %s
            RETURNING id, creator_id, brand_id
        """, (token,))

        result = cur.fetchone()
        conn.commit()
        cur.close()
        conn.close()

        if result:
            print(f"[tracking] Email opened: pipeline_id={result[0]}, creator={result[1]}, brand={result[2]}")

    except Exception as e:
        print(f"[tracking] Error logging open for token {token}: {e}")

    # Always return the pixel (even on error)
    return Response(
        TRACKING_PIXEL,
        mimetype='image/png',
        headers={
            'Cache-Control': 'no-cache, no-store, must-revalidate',
            'Pragma': 'no-cache',
            'Expires': '0'
        }
    )


# ── End Email Tracking ────────────────────────────────────────────────────────


def _estimate_package_value(category, brand_name=None):
    """
    Estimate average PR package value by category and brand positioning.
    Luxury/premium brands have higher values, mass market brands lower.
    """
    # Base values by category
    category_values = {
        'beauty': 75,
        'skincare': 100,
        'fashion': 120,
        'wellness': 85,
        'fitness': 70,
        'food': 50,
        'lifestyle': 90,
        'tech': 180,
        'home': 110,
        'haircare': 80,
        'jewelry': 200,
        'pets': 60,
        'luxury': 350,
        'baby & parenting': 90,
    }

    base_value = category_values.get((category or '').lower(), 90)

    # Adjust for luxury/premium brands based on name keywords
    if brand_name:
        name_lower = brand_name.lower()
        # Luxury indicators - higher value
        luxury_keywords = ['luxury', 'premium', 'couture', 'designer', 'haute',
                          'gucci', 'prada', 'chanel', 'dior', 'louis vuitton',
                          'cartier', 'tiffany', 'rolex', 'hermès', 'burberry']
        # Premium beauty/skincare brands
        premium_beauty = ['la mer', 'sk-ii', 'la prairie', 'sisley', 'drunk elephant',
                         'tatcha', 'sunday riley', 'augustinus bader', 'charlotte tilbury']
        # Mass market - lower value
        mass_market = ['drugstore', 'affordable', 'budget', 'walmart', 'target',
                      'elf', 'essence', 'nyx', 'maybelline', 'covergirl', 'loreal']

        if any(kw in name_lower for kw in luxury_keywords):
            base_value = int(base_value * 2.5)  # Luxury multiplier
        elif any(kw in name_lower for kw in premium_beauty):
            base_value = int(base_value * 1.8)  # Premium beauty multiplier
        elif any(kw in name_lower for kw in mass_market):
            base_value = int(base_value * 0.6)  # Mass market discount

    return base_value


def _iso(value):
    return value.isoformat() if hasattr(value, 'isoformat') else (value or None)


def _format_public_brand_list_item(b):
    """Format brand for directory cards (real stats only)."""
    response_rate, avg_days = resolve_brand_stats(
        b['slug'], b['category'], b['response_rate'], b['avg_response_time_days']
    )
    pitch_count, response_count = resolve_pitch_social_proof(
        b['slug'], b.get('pitch_count'), b.get('response_count'), response_rate
    )
    reply_signal = b.get('reply_signal')
    if reply_signal and reply_signal.get('tier') == 'cold':
        pitch_count = reply_signal['pitched']
        response_count = reply_signal['replied']
        response_rate = round(100 * response_count / pitch_count) if pitch_count else 0

    # Calculate estimated package value (considers category + brand positioning)
    estimated_value = _estimate_package_value(b['category'], b['brand_name'])

    # Get recent replies count (last 30 days) - use response_count as proxy
    recent_replies = response_count if response_count else 0

    return {
        'id': b['id'],
        'slug': b['slug'],
        'name': b['brand_name'],
        'logo': b['logo_url'],
        'coverImage': b.get('cover_image_url'),
        'website': b.get('website'),
        'description': b['description'][:200] if b['description'] else None,
        'category': b['category'],
        'niches': b['niches'],
        'minFollowers': b['min_followers'],
        'maxFollowers': b['max_followers'],
        'micro_friendly': b.get('micro_friendly'),
        'meta_ads': bool(b.get('meta_ads')),
        'platforms': b['platforms'],
        'regions': b['regions'],
        'responseRate': response_rate,
        'avgResponseTime': avg_days,
        'isFeatured': b['is_featured'],
        'hasApplication': b['has_application_form'],
        'hasDirectLink': b['has_direct_link'],
        'hasEmailContact': b['has_email_contact'],
        'isNew': b['created_at'] and (b['created_at'].date() >= (date.today() - timedelta(days=7))) if b.get('created_at') else False,
        'pitchStats': {
            'totalPitches': pitch_count,
            'totalResponses': response_count,
        },
        # New fields for quick wins
        'estimatedValue': estimated_value,
        'heroProduct': b.get('hero_product'),
        'collaborationType': b.get('collaboration_type') or 'gifted',
        'recentReplies': recent_replies,
        'roster_hunger': int(b.get('roster_hunger') or 0),
        'roster_fill_count': int(b.get('roster_fill_count') or 0),
        'roster_fill_target': int(b.get('roster_fill_target') or 0),
        'roster_slot_limit': int(b.get('roster_slot_limit') or 0),
        'roster_is_open': int(b.get('roster_is_open') or 0),
        'roster_spotlighted': int(b.get('roster_spotlighted') or 0),
        'roster_inbound': int(b.get('roster_inbound') or 0),
        'roster_open': int(b.get('roster_is_open') or b.get('roster_spotlighted') or 0) > 0,
        'roster_brand_viewed_at': _iso(b.get('roster_brand_viewed_at')),
        'roster_brand_emailed_at': _iso(b.get('roster_brand_emailed_at')),
        'reply_signal': reply_signal or None,
    }


def mask_email(email):
    """Mask email for teaser display: j***@nike.com"""
    if not email:
        return None
    try:
        local, domain = email.split('@')
        if len(local) <= 1:
            masked_local = local[0] + '***'
        else:
            masked_local = local[0] + '***'
        return f"{masked_local}@{domain}"
    except:
        return None


# IndexNow configuration
INDEXNOW_KEY = '5b821f1380424d116b8da378e4ca2f143a13f7236d7dd3db58d09cb3e0aeb736'
INDEXNOW_API_URL = 'https://api.indexnow.org/indexnow'

# CORS Configuration for Public Routes
ALLOWED_ORIGINS = [
    'http://localhost:3000',
    'http://localhost:3001',
    'https://app.newcollab.co',
    'https://newcollab.co',
    'https://www.newcollab.co',
    'https://api.newcollab.co'
]

@public_bp.after_request
def add_cors_headers(response):
    """Add CORS headers to all public route responses"""
    origin = request.headers.get('Origin')
    if origin in ALLOWED_ORIGINS:
        response.headers['Access-Control-Allow-Origin'] = origin
        response.headers['Access-Control-Allow-Methods'] = 'GET, POST, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization, X-CSRF-Token, Accept, X-Admin-Token'
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        response.headers['Access-Control-Max-Age'] = '3600'
    if request.method == 'GET' and (request.path or '').startswith('/api/public/brands'):
        response.headers.setdefault('Cache-Control', 'public, max-age=60, s-maxage=300')
    # The allowed origin is echoed back, so cached copies must be kept per origin: without this the CDN served
    # newcollab.co's Access-Control-Allow-Origin to app.newcollab.co (blocked by CORS) for up to an hour.
    vary = [v.strip() for v in (response.headers.get('Vary') or '').split(',') if v.strip()]
    if 'Origin' not in vary:
        response.headers['Vary'] = ', '.join(vary + ['Origin'])
    return response

def get_db_connection():
    """Get database connection"""
    return psycopg2.connect(
        host=os.getenv('DB_HOST'),
        port=os.getenv('DB_PORT', 5432),
        database=os.getenv('DB_NAME'),
        user=os.getenv('DB_USER'),
        password=os.getenv('DB_PASSWORD')
    )


def submit_to_indexnow(urls):
    """
    Submit URLs to IndexNow API for instant indexing

    Args:
        urls: Single URL string or list of URLs

    Returns:
        bool: True if successful, False otherwise
    """
    try:
        if isinstance(urls, str):
            urls = [urls]

        payload = {
            "host": "newcollab.co",
            "key": INDEXNOW_KEY,
            "keyLocation": f"https://newcollab.co/{INDEXNOW_KEY}.txt",
            "urlList": urls
        }

        response = requests.post(
            INDEXNOW_API_URL,
            headers={'Content-Type': 'application/json; charset=utf-8'},
            json=payload,
            timeout=10
        )

        if response.status_code == 200:
            print(f"✅ IndexNow: Successfully submitted {len(urls)} URLs")
            return True
        else:
            print(f"⚠️ IndexNow: Status {response.status_code} - {response.text}")
            return False

    except Exception as e:
        print(f"❌ IndexNow: Error submitting URLs: {str(e)}")
        return False

DIRECTORY_SHUFFLE_HOURS = 6


def directory_shuffle_seed(now=None):
    """Changes every DIRECTORY_SHUFFLE_HOURS so directory order within a tier rotates."""
    now = now or datetime.utcnow()
    return f"{now:%Y%m%d}-{now.hour // DIRECTORY_SHUFFLE_HOURS}"


def reply_evidence(conn):
    """What creators heard back from each brand, from Thanos's signals (services.thanos.signals), as badge stats
    plus the "replies" / "cold" id sets the public directory shows first / last. No creator here, so this is
    display order only; cold is Thanos's model.is_cold (via brand_reply_signal.classify)."""
    from services.brand_reply_signal import classify, from_thanos
    from services.thanos import signals

    stats = from_thanos(signals.load(conn))
    tiers = {bid: classify(stat) for bid, stat in stats.items()}
    replies = [bid for bid, tier in tiers.items() if tier == "replies"]
    cold = [bid for bid, tier in tiers.items() if tier == "cold"]
    return stats, {"replies": replies or [0], "cold": cold or [0]}


@public_bp.route('/brands', methods=['GET'])
@scraper_rate_limit
def get_public_brands():
    """
    Public endpoint: Get paginated brand directory
    No auth required - optimized for SEO discovery

    Query params:
    - page: int (default 1)
    - limit: int (default 24, max 100)
    - category: filter by category
    - niche: filter by niche
    - micro_friendly: only brands marked micro-friendly
    - recruiting: only brands with an admin-pushed live gift roster
    - hot: only 🔥 brands (found running ads with UGC creators by our Meta Ads Library crawl)
    - search: search brand names
    - activity: filter by brand activity ('new', 'active', 'responsive')
    - contact_type: filter by contact availability ('application', 'email')
    - prefer_niches: comma-separated user niches — soft-sort matching categories first (Discover)
    """
    try:
        page = int(request.args.get('page', 1))
        limit = min(int(request.args.get('limit', 24)), 100)  # Cap at 100
        offset = (page - 1) * limit

        category = request.args.get('category')
        niche = request.args.get('niche')
        search = request.args.get('search', '').strip()
        activity = request.args.get('activity')  # 'new', 'active', 'responsive'
        contact_type = request.args.get('contact_type')  # 'application', 'email'
        region = request.args.get('region')  # 'Australia', 'US', 'UK', 'Canada', etc.
        micro_friendly = str(request.args.get('micro_friendly') or '').lower() in ('1', 'true', 'yes')
        recruiting = str(request.args.get('recruiting') or '').lower() in ('1', 'true', 'yes')
        hot = str(request.args.get('hot') or '').lower() in ('1', 'true', 'yes')  # 🔥 running UGC ads (Meta crawl)
        # rank=ugc (in-app Directory, Dec 2026): rank by UGC signals, open gift lists no longer lead the results.
        rank_ugc = str(request.args.get('rank') or '').lower() == 'ugc'
        # ids=1,2,3: only these brands (the Directory's "Saved" filter). Public data only, at most 200 ids.
        only_ids = [int(x) for x in str(request.args.get('ids') or '').split(',') if x.strip().isdigit()][:200]
        slug = request.args.get('slug')  # Exact slug match for fetching specific brand
        # Soft sort only (Discover): user-selected niches first — does not filter the feed
        prefer_niches = []
        prefer_expand = {
            'parenting': ['baby'],
            'mom': ['baby'],
            'kids': ['baby'],
            'family': ['baby', 'lifestyle'],
            'makeup': ['beauty'],
            'skincare': ['skincare', 'beauty'],
            'haircare': ['haircare', 'beauty'],
            'beauty': ['beauty', 'skincare', 'haircare'],
        }
        for part in (request.args.get('prefer_niches') or '').split(','):
            part = part.strip().lower()
            if not part:
                continue
            try:
                canon = normalize_category(part)
            except Exception:
                canon = None
            base = (canon or part).lower()
            if base == 'other':
                base = part  # keep raw token like parenting
            prefer_niches.append(base)
            prefer_niches.extend(prefer_expand.get(base, []))
            prefer_niches.extend(prefer_expand.get(part, []))
        if prefer_niches:
            seen = set()
            prefer_niches = [
                n for n in prefer_niches
                if n and n != 'other' and not (n in seen or seen.add(n))
            ]

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        from services.roster_demand import ensure_campaign_spotlight_column
        ensure_campaign_spotlight_column(cursor, conn)
        from services.brand_reply_signal import annotate as annotate_reply
        reply_stats, reply_ids = reply_evidence(conn)
        reply_order = "(b.id = ANY(%s)) DESC, (b.id = ANY(%s)) ASC,"

        # Build query with filters (includes pitch stats from creator_pipeline)
        query = f"""
            SELECT
                b.id,
                b.slug,
                b.brand_name,
                b.logo_url,
                b.cover_image_url,
                b.website,
                b.description,
                b.category,
                b.niches,
                b.min_followers,
                b.max_followers,
                b.micro_friendly,
                b.platforms,
                b.regions,
                b.response_rate,
                b.avg_response_time_days,
                b.is_featured,
                b.has_application_form,
                b.collaboration_type,
                b.avg_product_value,
                b.hero_product,
                b.created_at,
                (b.source = 'meta_ads_library') AS meta_ads,
                CASE WHEN b.application_form_url IS NOT NULL THEN TRUE ELSE FALSE END as has_direct_link,
                CASE WHEN b.contact_email IS NOT NULL THEN TRUE ELSE FALSE END as has_email_contact,
                COALESCE(ps.pitch_count, 0) as pitch_count,
                COALESCE(ps.response_count, 0) as response_count,
                {ROSTER_DEMAND_SELECT}
            FROM pr_brands b
            LEFT JOIN (
                SELECT
                    brand_id,
                    COUNT(*) FILTER (WHERE pitched_at IS NOT NULL) as pitch_count,
                    COUNT(*) FILTER (WHERE stage IN ('responded', 'accepted', 'received', 'shipped')) as response_count
                FROM creator_pipeline
                GROUP BY brand_id
            ) ps ON b.id = ps.brand_id
            {ROSTER_DEMAND_JOIN}
            WHERE (COALESCE(b.status, 'published') = 'published')
        """
        params = []

        # Exact slug match (for fetching specific brand via ?slug=xxx)
        if slug:
            query += " AND b.slug = %s"
            params.append(slug)

        if category:
            canon_category = normalize_category(category)
            if canon_category:
                query += " AND b.category = %s"
                params.append(canon_category)

        if niche:
            query += " AND %s = ANY(b.niches)"
            params.append(niche)

        if search:
            query += " AND b.brand_name ILIKE %s"
            params.append(f'%{search}%')

        # Activity filters
        if activity == 'new':
            # "Added recently" - no date filter, just sort by newest (handled in ORDER BY)
            pass  # Sorting handled below
        elif activity == 'active':
            # Brands actively accepting PR
            query += " AND (to_jsonb(b) ->> 'gifting_confirmed_at') IS NOT NULL"
        elif activity == 'responsive':
            query += " AND (b.id = ANY(%s) OR (b.response_rate >= 50 AND b.id != ALL(%s)))"
            params.extend([reply_ids['replies'], reply_ids['cold']])

        # Contact type filters
        if contact_type == 'application':
            # Has an application form URL
            query += " AND b.application_form_url IS NOT NULL"
        elif contact_type == 'email':
            # Has a contact email
            query += " AND b.contact_email IS NOT NULL"

        if micro_friendly:
            query += " AND COALESCE(b.micro_friendly, FALSE) = TRUE"

        if hot:
            query += " AND b.source = 'meta_ads_library'"

        if only_ids:
            query += " AND b.id = ANY(%s)"
            params.append(only_ids)

        if recruiting:
            # Open gift lists still taking applicants: listing not closed and
            # list under 15 creators. Matches the Directory filter to the desk.
            query += """
                AND (
                    COALESCE(roster_demand.spotlighted, 0) = 1
                    OR COALESCE(roster_demand.is_open, 0) = 1
                )
            """

        # Region filter (JSONB array contains). US matches common stored labels.
        if region:
            region_aliases = {
                'US': ['US', 'USA', 'United States', 'worldwide', 'Worldwide'],
                'USA': ['US', 'USA', 'United States', 'worldwide', 'Worldwide'],
            }
            aliases = region_aliases.get(region, [region])
            query += " AND (" + " OR ".join(["b.regions @> %s::jsonb"] * len(aliases)) + ")"
            params.extend([f'["{alias}"]' for alias in aliases])

        # Order: niche match first, then underfilled live rosters, then featured / recency
        if activity == 'new':
            # "Added recently" - sort by newest first, ignore featured
            if prefer_niches:
                query += """
                    ORDER BY
                        CASE WHEN LOWER(b.category) = ANY(%s) THEN 0 ELSE 1 END,
                        b.created_at DESC NULLS LAST,
                        COALESCE(roster_demand.hunger, 0) DESC,
                        b.brand_name ASC
                    LIMIT %s OFFSET %s
                """
                params.extend([prefer_niches, limit, offset])
            else:
                query += """
                    ORDER BY
                        b.created_at DESC NULLS LAST,
                        COALESCE(roster_demand.hunger, 0) DESC,
                        b.brand_name ASC
                    LIMIT %s OFFSET %s
                """
                params.extend([limit, offset])
        else:
            # Live rosters first, then brands that reply, then the creator's niches.
            # Inside each tier the order rotates every few hours so the feed never looks frozen;
            # the seed is fixed within a window so pagination stays consistent.
            niche_order = "CASE WHEN LOWER(b.category) = ANY(%s) THEN 0 ELSE 1 END," if prefer_niches else ""
            lead_order = (
                "(b.source = 'meta_ads_library') DESC,"
                if rank_ugc else
                """COALESCE(roster_demand.spotlighted, 0) DESC,
                    COALESCE(roster_demand.is_open, 0) DESC,
                    (COALESCE(roster_demand.hunger, 0) > 0) DESC,"""
            )
            query += f"""
                ORDER BY
                    {lead_order}
                    {reply_order}
                    {niche_order}
                    COALESCE(b.is_featured, FALSE) DESC,
                    md5(b.id::text || %s),
                    b.brand_name ASC
                LIMIT %s OFFSET %s
            """
            params.extend([reply_ids['replies'], reply_ids['cold']])
            if prefer_niches:
                params.append(prefer_niches)
            params.extend([directory_shuffle_seed(), limit, offset])

        # Sort in memory, not on disk (Dec 2026: this list was a top user of the database's disk IO budget).
        # SET LOCAL lasts this transaction only.
        cursor.execute("SET LOCAL work_mem = '16MB'")
        cursor.execute(query, params)
        brands = annotate_reply([dict(b) for b in cursor.fetchall()], reply_stats)

        # Get total count for pagination
        count_query = """
            SELECT COUNT(*) as total
            FROM pr_brands
            WHERE (COALESCE(status, 'published') = 'published')
        """
        count_params = []

        if category:
            canon_category = normalize_category(category)
            if canon_category:
                count_query += " AND category = %s"
                count_params.append(canon_category)
        if niche:
            count_query += " AND %s = ANY(niches)"
            count_params.append(niche)
        if search:
            count_query += " AND brand_name ILIKE %s"
            count_params.append(f'%{search}%')

        # Activity filters for count
        if activity == 'new':
            pass  # "Added recently" just sorts, doesn't filter
        elif activity == 'active':
            count_query += " AND (to_jsonb(pr_brands) ->> 'gifting_confirmed_at') IS NOT NULL"
        elif activity == 'responsive':
            count_query += " AND (id = ANY(%s) OR (response_rate >= 50 AND id != ALL(%s)))"
            count_params.extend([reply_ids['replies'], reply_ids['cold']])

        # Contact type filters for count
        if contact_type == 'application':
            count_query += " AND application_form_url IS NOT NULL"
        elif contact_type == 'email':
            count_query += " AND contact_email IS NOT NULL"

        if micro_friendly:
            count_query += " AND COALESCE(micro_friendly, FALSE) = TRUE"

        if hot:
            count_query += " AND source = 'meta_ads_library'"

        if only_ids:
            count_query += " AND id = ANY(%s)"
            count_params.append(only_ids)

        if recruiting:
            count_query += """
                AND (
                    EXISTS (
                        SELECT 1 FROM brand_pr_campaigns c
                        WHERE c.brand_id = pr_brands.id
                          AND c.status = 'active'
                          AND c.creator_spotlighted_at IS NOT NULL
                    )
                    OR EXISTS (
                        SELECT 1 FROM brand_pr_campaigns c
                        JOIN opportunities o ON o.id = pr_brands.source_opportunity_id
                        WHERE c.brand_id = pr_brands.id
                          AND c.status = 'active'
                          AND o.status = 'live'
                          AND (o.closes_at IS NULL OR o.closes_at > NOW())
                    )
                )
                AND (
                    SELECT COUNT(*) FROM brand_pr_applications a
                    WHERE a.brand_id = pr_brands.id
                      AND a.status IN ('review', 'ships', 'posted')
                ) < 15
            """

        # Region filter for count
        if region:
            region_aliases = {
                'US': ['US', 'USA', 'United States', 'worldwide', 'Worldwide'],
                'USA': ['US', 'USA', 'United States', 'worldwide', 'Worldwide'],
            }
            aliases = region_aliases.get(region, [region])
            count_query += " AND (" + " OR ".join(["regions @> %s::jsonb"] * len(aliases)) + ")"
            count_params.extend([f'["{alias}"]' for alias in aliases])

        cursor.execute(count_query, count_params)
        total_count = cursor.fetchone()['total']

        cursor.close()
        conn.close()

        # Format response (NO sensitive data like email or application URLs)
        return jsonify({
            'brands': [_format_public_brand_list_item(b) for b in brands],
            'pagination': {
                'page': page,
                'limit': limit,
                'total': total_count,
                'totalPages': (total_count + limit - 1) // limit
            }
        }), 200

    except Exception as e:
        print(f"Error fetching public brands: {str(e)}")
        return jsonify({'error': 'Failed to fetch brands'}), 500


@public_bp.route('/brand-index', methods=['GET'])
@scraper_rate_limit
def get_public_brand_index():
    """Every indexable published brand (slug, name, category, lastmod) for the
    sitemap and the A-Z directory. Uses the same rule as the brand page."""
    try:
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        cursor.execute("""
            SELECT slug, brand_name, category, logo_url, description, hero_product,
                   target_audience, price_point, avg_product_value, collaboration_type,
                   regions, instagram_handle, tiktok_handle, application_method,
                   product_types, niches, min_followers,
                   -- The page's content date: published, enriched or rewritten. Not updated_at, which internal
                   -- jobs bump (Dec 2026: a niche-tag backfill gave 2,726 pages the same lastmod overnight).
                   GREATEST(created_at, published_at::timestamp, enriched_at,
                            (to_jsonb(pr_brands) ->> 'description_rewritten_at')::timestamptz::timestamp) AS updated_at
            FROM pr_brands
            WHERE COALESCE(status, 'published') = 'published' AND slug IS NOT NULL
            ORDER BY LOWER(brand_name)
        """)
        rows = cursor.fetchall()
        cursor.close()
        conn.close()
        brands = [{
            'slug': r['slug'],
            'name': r['brand_name'],
            'category': r['category'],
            'updatedAt': r['updated_at'].isoformat() if r.get('updated_at') else None,
        } for r in rows if is_indexable(r)]
        response = jsonify({'brands': brands, 'total': len(brands)})
        response.headers['Cache-Control'] = 'public, max-age=600, s-maxage=3600'
        return response, 200
    except Exception as e:
        print(f"Error fetching brand index: {str(e)}")
        return jsonify({'error': 'Failed to fetch brand index'}), 500


@public_bp.route('/brands/<slug>', methods=['GET'])
@scraper_rate_limit
def get_public_brand(slug):
    """
    Public endpoint: Get single brand details by slug

    SECURITY: This endpoint does NOT expose:
    - application_form_url (gated behind signup)
    - contact_email (gated behind Pro tier)

    Instead, returns:
    - locked: true/false to indicate if user needs to upgrade
    - applicationMethod: tells frontend what type of gate to show
    """
    try:
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        cursor.execute("""
            SELECT
                b.id,
                b.slug,
                b.brand_name,
                b.logo_url,
                b.cover_image_url,
                b.website,
                b.description,
                b.instagram_handle,
                b.tiktok_handle,
                b.category,
                b.niches,
                b.product_types,
                b.min_followers,
                b.max_followers,
                b.platforms,
                b.regions,
                b.has_application_form,
                b.response_rate,
                b.avg_response_time_days,
                b.is_featured,
                b.application_method,
                b.seo_title,
                b.seo_description,
                b.contact_email,
                b.hero_product,
                b.target_audience,
                b.tone,
                b.price_point,
                b.avg_product_value,
                b.collaboration_type,
                b.micro_friendly,
                b.accepting_pr,
                (to_jsonb(b) ->> 'gifting_confirmed_at') IS NOT NULL AS gifting_confirmed,
                to_jsonb(b) ->> 'gifting_signal' AS gifting_signal,
                b.youtube_handle,
                b.pr_social_profile,
                b.pr_example_posts,
                b.updated_at,
                b.last_verified_at,
                b.source,
                b.created_at,
                CASE
                    WHEN b.application_form_url IS NOT NULL THEN TRUE
                    ELSE FALSE
                END as has_direct_link,
                CASE
                    WHEN b.contact_email IS NOT NULL THEN TRUE
                    ELSE FALSE
                END as has_email_contact,
                COALESCE(ps.pitch_count, 0) as pitch_count,
                COALESCE(ps.response_count, 0) as response_count
            FROM pr_brands b
            LEFT JOIN (
                SELECT
                    brand_id,
                    COUNT(*) FILTER (WHERE pitched_at IS NOT NULL) as pitch_count,
                    COUNT(*) FILTER (WHERE stage IN ('responded', 'accepted', 'received', 'shipped')) as response_count
                FROM creator_pipeline
                GROUP BY brand_id
            ) ps ON b.id = ps.brand_id
            WHERE b.slug = %s AND (COALESCE(b.status, 'published') = 'published')
        """, (slug,))

        brand = cursor.fetchone()
        reply_signal = None
        ugc = None
        if brand and brand.get('id'):
            from services.brand_reply_signal import signal_for
            from services.brand_ugc import brand_ugc
            reply_signal = signal_for(reply_evidence(conn)[0].get(int(brand['id'])))
            ugc = brand_ugc(cursor, brand)
        cursor.close()
        conn.close()

        if not brand:
            return jsonify({'error': 'Brand not found'}), 404

        response_rate, avg_days = public_brand_stats(
            brand['slug'], brand['category'], brand['response_rate'], brand['avg_response_time_days']
        )
        pitch_count, response_count = public_pitch_social_proof(
            brand['slug'], brand['pitch_count'], brand['response_count'], response_rate
        )
        if reply_signal and reply_signal.get('tier') == 'cold':
            pitch_count = reply_signal['pitched']
            response_count = reply_signal['replied']
            response_rate = round(100 * response_count / pitch_count) if pitch_count else 0

        # Format public response
        response = {
            'slug': brand['slug'],
            'name': brand['brand_name'],
            'logo': brand['logo_url'],
            'coverImage': brand['cover_image_url'],
            'website': brand['website'],
            'description': brand['description'],
            'instagram': brand['instagram_handle'],
            'tiktok': brand['tiktok_handle'],
            'category': brand['category'],
            'niches': brand['niches'],
            'productTypes': brand['product_types'],
            'requirements': {
                'minFollowers': brand['min_followers'],
                'maxFollowers': brand['max_followers'],
                'platforms': brand['platforms'],
                'regions': brand['regions']
            },
            'stats': {
                'responseRate': response_rate,
                'avgResponseTime': avg_days,
                'totalPitches': pitch_count,
                'totalResponses': response_count,
            },
            'responseRate': response_rate,
            'avgResponseTime': avg_days,
            'reply_signal': reply_signal,
            'isFeatured': brand['is_featured'],
            'applicationMethod': brand['application_method'],
            # Gated fields - tell frontend what's locked (show masked email to create desire)
            'gated': {
                'hasDirectLink': brand['has_direct_link'],
                'hasEmailContact': brand['has_email_contact'],
                'maskedEmail': mask_email(brand['contact_email']),  # Shows "j***@nike.com"
                'directLink': {'locked': True, 'requiresAuth': True},
                'emailContact': {'locked': True, 'requiresPro': True}
            },
            # SEO metadata
            'seo': {
                'title': brand['seo_title'],
                'description': brand['seo_description']
            }
        }
        response.update(public_seo_fields(
            brand, estimated_value=_estimate_package_value(brand['category'], brand['brand_name'])
        ))
        response['ugc'] = ugc

        return jsonify(response), 200

    except Exception as e:
        print(f"Error fetching brand {slug}: {str(e)}")
        return jsonify({'error': 'Failed to fetch brand details'}), 500


@public_bp.route('/brands/<slug>/unlock', methods=['POST'])
def unlock_brand_access(slug):
    """
    Authenticated endpoint: Get gated brand data
    Requires: User must be logged in

    Request body:
    - unlock_type: 'application' (FREE), 'contact' (PRO only), or 'all' (PRO only)

    Returns: Requested data based on unlock_type and user tier
    """
    from flask import session, current_app as app
    from datetime import date

    print(f"\n{'='*60}")
    print(f"🔓 UNLOCK ENDPOINT CALLED - Brand: {slug}")
    print(f"{'='*60}\n")

    try:
        # Get unlock type from request body
        data = request.get_json() or {}
        unlock_type = data.get('unlock_type', 'application')  # Default to application for backwards compatibility

        print(f"📋 Unlock type requested: {unlock_type}")

        # Check authentication
        user_id = session.get('user_id')
        creator_id = session.get('creator_id')

        if not user_id or not creator_id:
            return jsonify({'error': 'Authentication required'}), 401

        # Get user's subscription tier AND quota tracking
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        cursor.execute("""
            SELECT subscription_tier, daily_unlocks_used, last_unlock_date
            FROM creators
            WHERE id = %s
        """, (creator_id,))

        creator = cursor.fetchone()
        if not creator:
            return jsonify({'error': 'Creator not found'}), 404

        tier = creator['subscription_tier'] or 'free'
        is_pro = tier == 'pro'

        app.logger.info(f"🔍 Unlock request - Creator ID: {creator_id}, Tier: {tier}, Type: {unlock_type}")
        print(f"🔍 Unlock request - Creator ID: {creator_id}, Tier: {tier}, Type: {unlock_type}")

        # Check if user is trying to unlock contact email without PRO
        if unlock_type in ['contact', 'all'] and not is_pro:
            conn.close()
            return jsonify({
                'error': 'Pro subscription required to unlock contact emails',
                'upgrade_required': True
            }), 403

        # Check MONTHLY unlock limit for FREE users (only for application unlocks)
        if tier == 'free' and unlock_type == 'application':
            today = date.today()
            month_start = today.replace(day=1)
            last_unlock = creator.get('last_unlock_date')
            monthly_unlocks = creator.get('daily_unlocks_used', 0)  # Reusing column for monthly tracking

            app.logger.info(f"🔍 Free user quota check - Current: {monthly_unlocks}/3, Last unlock: {last_unlock}, Month start: {month_start}")
            print(f"🔍 Free user quota check - Current: {monthly_unlocks}/3, Last unlock: {last_unlock}, Month start: {month_start}")

            # Reset if it's a new month
            if last_unlock is None or last_unlock < month_start:
                monthly_unlocks = 0
                app.logger.info(f"🔄 Resetting monthly counter (new month or first unlock)")
                print(f"🔄 Resetting monthly counter (new month or first unlock)")

            # Check if limit reached - 3 unlocks per MONTH
            MONTHLY_LIMIT = 3
            if monthly_unlocks >= MONTHLY_LIMIT:
                app.logger.warning(f"🚫 Monthly quota limit reached for creator {creator_id}")
                print(f"🚫 Monthly quota limit reached for creator {creator_id}")
                conn.close()
                return jsonify({
                    'error': f"You've used all {MONTHLY_LIMIT} free brand unlocks this month. Go Pro and Polly runs your week: pitches from your Gmail, follow-ups, and the reply that turns a yes into paid. Applications are unlimited.",
                    'upgrade_required': True,
                    'current_count': monthly_unlocks,
                    'limit': MONTHLY_LIMIT
                }), 403

        # Get brand data
        cursor.execute("""
            SELECT
                brand_name,
                application_form_url,
                contact_email,
                application_method
            FROM pr_brands
            WHERE slug = %s
        """, (slug,))

        brand = cursor.fetchone()
        if not brand:
            return jsonify({'error': 'Brand not found'}), 404

        # Build response based on unlock_type
        response = {
            'brandName': brand['brand_name'],
            'applicationMethod': brand['application_method']
        }

        # Return data based on unlock_type
        if unlock_type == 'application':
            # Application URL only (FREE tier can access)
            if brand['application_form_url']:
                response['applicationUrl'] = brand['application_form_url']
            else:
                response['message'] = 'No public application form available for this brand.'

        elif unlock_type == 'contact':
            # Contact email only (PRO required - already checked above)
            if brand['contact_email']:
                response['contactEmail'] = brand['contact_email']
            else:
                response['message'] = 'No contact email available for this brand.'
            response['isPro'] = True

        elif unlock_type == 'all':
            # Both application URL and contact email (PRO required - already checked above)
            response['applicationUrl'] = brand['application_form_url']
            response['contactEmail'] = brand['contact_email']
            response['isPro'] = True

        # Auto-save to creator's pipeline
        # Check if brand was already saved before
        cursor.execute("""
            SELECT id FROM creator_pipeline
            WHERE creator_id = %s AND brand_id = (SELECT id FROM pr_brands WHERE slug = %s)
        """, (creator_id, slug))
        already_saved = cursor.fetchone() is not None

        cursor.execute("""
            INSERT INTO creator_pipeline (creator_id, brand_id, stage, created_at)
            SELECT %s, id, 'saved', NOW()
            FROM pr_brands
            WHERE slug = %s
            ON CONFLICT (creator_id, brand_id) DO UPDATE SET updated_at = NOW()
        """, (creator_id, slug))

        # Update counters based on tier and unlock type
        if tier == 'free' and unlock_type == 'application':
            # FREE users unlocking application: increment MONTHLY quota
            today = date.today()
            if not already_saved:
                cursor.execute('''
                    UPDATE creators
                    SET brands_saved_count = brands_saved_count + 1,
                        daily_unlocks_used = daily_unlocks_used + 1,
                        last_unlock_date = %s
                    WHERE id = %s
                ''', (today, creator_id))
                app.logger.info(f"✅ New brand saved - incremented both counters for creator {creator_id}")
                print(f"✅ New brand saved - incremented both counters for creator {creator_id}")
            else:
                cursor.execute('''
                    UPDATE creators
                    SET daily_unlocks_used = daily_unlocks_used + 1,
                        last_unlock_date = %s
                    WHERE id = %s
                ''', (today, creator_id))
                app.logger.info(f"✅ Re-unlocked existing brand - incremented monthly quota for creator {creator_id}")
                print(f"✅ Re-unlocked existing brand - incremented monthly quota for creator {creator_id}")
        elif is_pro:
            # PRO users: only increment brands_saved_count if it's a new brand (no daily quota)
            if not already_saved:
                cursor.execute('''
                    UPDATE creators
                    SET brands_saved_count = brands_saved_count + 1
                    WHERE id = %s
                ''', (creator_id,))
                app.logger.info(f"✅ New brand saved - incremented brands_saved_count for PRO creator {creator_id}")
                print(f"✅ New brand saved - incremented brands_saved_count for PRO creator {creator_id}")

        conn.commit()

        cursor.close()
        conn.close()

        return jsonify(response), 200

    except Exception as e:
        print(f"Error unlocking brand {slug}: {str(e)}")
        return jsonify({'error': 'Failed to unlock brand data'}), 500


@public_bp.route('/hot-brand-ids', methods=['GET'])
def get_hot_brand_ids():
    """Ids of 🔥 brands (found or re-seen running ads by our Meta Ads Library crawl in the last 30 days), so every
    brand card in the app can show the tag without each endpoint carrying it. Small, public, cached for an hour."""
    try:
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            from services.meta_ads_signal import HOT_SQL
            cur.execute(f"""SELECT b.id FROM pr_brands b LEFT JOIN brand_ad_signals s ON s.brand_id = b.id
                            WHERE {HOT_SQL}""")
            ids = [int(r[0]) for r in cur.fetchall()]
        finally:
            conn.close()
        resp = jsonify({'ids': ids})
        resp.headers['Cache-Control'] = 'public, max-age=3600'
        return resp, 200
    except Exception as e:
        print(f"Error fetching hot brand ids: {e}")
        return jsonify({'ids': []}), 200


@public_bp.route('/ugc-brands', methods=['GET'])
@scraper_rate_limit
def get_public_ugc_brands():
    """Brands with real UGC signals (open brief, creator-style ads, seen running ads in 30 days, confirmed gifting).
    ?category=<cat> for one hub (best signals first); without it, the categories with enough brands for a hub."""
    from services.brand_ugc import ugc_hub, ugc_hub_index
    category = (request.args.get('category') or '').strip().lower()
    try:
        conn = get_db_connection()
        try:
            cur = conn.cursor(cursor_factory=RealDictCursor)
            data = ugc_hub(cur, category) if category else {'categories': ugc_hub_index(cur)}
        finally:
            conn.close()
        resp = jsonify(data)
        resp.headers['Cache-Control'] = 'public, max-age=900, s-maxage=3600'
        return resp, 200
    except Exception as e:
        print(f"Error building UGC brands hub: {e}")
        return jsonify({'error': 'Failed to load UGC brands'}), 500


@public_bp.route('/brands-running-ugc-ads', methods=['GET'])
@scraper_rate_limit
def get_public_brands_running_ads():
    """Brands running UGC ads right now (all categories): the monthly SEO page."""
    from services.brand_ugc import brands_running_ads
    try:
        conn = get_db_connection()
        try:
            data = brands_running_ads(conn.cursor(cursor_factory=RealDictCursor))
        finally:
            conn.close()
        resp = jsonify(data)
        resp.headers['Cache-Control'] = 'public, max-age=900, s-maxage=3600'
        return resp, 200
    except Exception as e:
        print(f"Error building brands-running-ugc-ads: {e}")
        return jsonify({'error': 'Failed to load brands'}), 500


@public_bp.route('/brands-replying', methods=['GET'])
@scraper_rate_limit
def get_public_brands_replying():
    """Brands that answered creators who pitched them on Newcollab (creator counts only): the monthly SEO page."""
    from services.brand_ugc import brands_replying
    try:
        conn = get_db_connection()
        try:
            data = brands_replying(conn.cursor(cursor_factory=RealDictCursor))
        finally:
            conn.close()
        resp = jsonify(data)
        resp.headers['Cache-Control'] = 'public, max-age=900, s-maxage=3600'
        return resp, 200
    except Exception as e:
        print(f"Error building brands-replying: {e}")
        return jsonify({'error': 'Failed to load brands'}), 500


@public_bp.route('/tiktok-media', methods=['GET'])
@scraper_rate_limit
def get_public_tiktok_media():
    """Our stored copy (MP4 + cover) of TikTok videos a page shows: ?ids=1,2&handles=a,b (same order, up to 24).
    Unknown ids are queued for the media cron; the page shows its own placeholder until they are stored."""
    from services.tiktok_media import clean_ids, lookup
    ids = [x for x in (request.args.get('ids') or '').split(',') if x]
    handles = (request.args.get('handles') or '').split(',')
    pairs = clean_ids(ids, handles)
    if not pairs:
        return jsonify({'media': {}}), 200
    try:
        conn = get_db_connection()
        try:
            media = lookup(conn, pairs)
        finally:
            conn.close()
        resp = jsonify({'media': media})
        ready = all((m.get('video') or m.get('cover')) for m in media.values()) and len(media) == len(pairs)
        resp.headers['Cache-Control'] = 'public, max-age=3600, s-maxage=86400' if ready else 'public, max-age=60'
        return resp, 200
    except Exception as e:
        print(f"Error looking up TikTok media: {e}")
        return jsonify({'media': {}}), 200


@public_bp.route('/cron/tiktok-media', methods=['GET', 'POST'])
def cron_tiktok_media():
    """Every 10 minutes: store finished downloads and start one Apify run for queued videos."""
    from services.admin_auth import cron_request_ok
    from services.tiktok_media import collect
    if not cron_request_ok():
        return jsonify({'success': False, 'error': 'unauthorized'}), 401
    conn = get_db_connection()
    try:
        return jsonify({'success': True, **collect(conn)}), 200
    except Exception as e:
        print(f"[tiktok_media] cron failed: {e}")
        return jsonify({'success': False, 'error': 'media run failed'}), 500
    finally:
        conn.close()


@public_bp.route('/showcase', methods=['GET'])
@scraper_rate_limit
def get_public_showcase():
    """Live teasers for the newcollab.co feature pages: latest paid UGC gigs, this week's UGC Pulse hooks and
    brands running ads with UGC creators. No contacts or apply links. Cached for an hour."""
    from services.public_showcase import showcase
    try:
        conn = get_db_connection()
        try:
            data = showcase(conn)
        finally:
            conn.close()
        resp = jsonify(data)
        resp.headers['Cache-Control'] = 'public, max-age=900, s-maxage=3600'
        return resp, 200
    except Exception as e:
        print(f"Error building public showcase: {e}")
        return jsonify({'gigs': [], 'hooks': [], 'hot_brands': [], 'counts': {}}), 200


@public_bp.route('/ugc-portfolios', methods=['GET'])
@scraper_rate_limit
def get_public_ugc_portfolios():
    """Recently approved creators' public UGC portfolios, grouped by niche, for the examples hub on newcollab.co.
    Same quality pool as the brand cold emails (services/brand_creator_picks.py). ?hub=<slug> for one niche."""
    from services.brand_creator_picks import PORTFOLIO_HUBS, portfolio_hub
    hub = (request.args.get('hub') or '').strip().lower() or None
    if hub and hub not in PORTFOLIO_HUBS:
        return jsonify({'error': 'unknown hub'}), 404
    try:
        conn = get_db_connection()
        try:
            data = portfolio_hub(conn.cursor(cursor_factory=RealDictCursor), hub)
        finally:
            conn.close()
        resp = jsonify(data)
        resp.headers['Cache-Control'] = 'public, max-age=1800'
        return resp, 200
    except Exception as e:
        print(f"Error building UGC portfolio hub: {e}")
        return jsonify({'hubs': [], 'hub': hub, 'creators': [], 'total': 0}), 200


@public_bp.route('/ugc-tools/<tool>', methods=['POST'])
@scraper_rate_limit
def run_public_ugc_tool(tool):
    """Free UGC tools on newcollab.co/tools (hooks, script, pitch). Unauthenticated: inputs are validated, each IP
    gets PER_IP_PER_HOUR runs, and AI runs stop at DAILY_AI_CAP (template output after that)."""
    from services import ugc_tools
    from services.public_brand_guard import _ip_bucket
    if tool not in ugc_tools.TOOLS:
        return jsonify({'error': 'unknown tool'}), 404
    try:
        inp = ugc_tools.parse_input(tool, request.get_json(silent=True) or {})
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    ip_hash = _ip_bucket()
    try:
        conn = get_db_connection()
    except Exception as e:
        print(f"[ugc_tools] db unavailable: {e}")
        return jsonify({**ugc_tools.template_output(tool, inp), 'source': 'template'}), 200
    try:
        cur = conn.cursor()
        gate = ugc_tools.allowed(cur, ip_hash)
        if not gate['ok']:
            return jsonify({'error': 'You have used the free tools a lot this hour. Try again in a little while.'}), 429
        out = ugc_tools.generate(tool, inp, use_ai=gate['ai'])
        ugc_tools.record(cur, tool, ip_hash, inp, out.get('source') or 'template')
        conn.commit()
        return jsonify(out), 200
    except Exception as e:
        print(f"[ugc_tools] {tool} failed: {e}")
        return jsonify({**ugc_tools.template_output(tool, inp), 'source': 'template'}), 200
    finally:
        conn.close()


@public_bp.route('/categories', methods=['GET'])
def get_categories():
    """
    Public endpoint: Get all unique categories with brand counts
    Used for directory filters
    """
    try:
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        cursor.execute("""
            SELECT
                category,
                COUNT(*) as brand_count
            FROM pr_brands
            WHERE (COALESCE(status, 'published') = 'published')
              AND category IS NOT NULL
              AND TRIM(category) != ''
            GROUP BY category
        """)

        rows = cursor.fetchall()
        cursor.close()
        conn.close()

        return jsonify({
            'categories': aggregate_category_counts(rows)
        }), 200

    except Exception as e:
        print(f"Error fetching categories: {str(e)}")
        return jsonify({'error': 'Failed to fetch categories'}), 500


@public_bp.route('/cron/brand-descriptions', methods=['GET', 'POST'])
def cron_brand_descriptions():
    """Every 10 minutes: rewrite a few thin brand descriptions from the brand's own website (grounded, checked)."""
    from services.admin_auth import cron_request_ok
    if not cron_request_ok():
        return jsonify({'success': False, 'error': 'unauthorized'}), 401
    from services.brand_description_rewrite import rewrite_batch
    conn = get_db_connection()
    try:
        return jsonify({'success': True, **rewrite_batch(conn, limit=min(int(request.args.get('limit') or 12), 30))})
    except Exception as err:  # noqa: BLE001
        conn.rollback()
        print(f"[brand-descriptions] cron failed: {type(err).__name__}: {err}")
        return jsonify({'success': False, 'error': 'rewrite failed'}), 500
    finally:
        conn.close()


@public_bp.route('/cron/indexnow', methods=['GET', 'POST'])
def cron_indexnow():
    """Daily: tell IndexNow (Bing, Copilot, ChatGPT search) about brand pages published or changed since the last run."""
    from services.admin_auth import cron_request_ok
    if not cron_request_ok():
        return jsonify({'success': False, 'error': 'unauthorized'}), 401
    from services.indexnow_daily import run
    conn = get_db_connection()
    try:
        return jsonify({'success': True, **run(conn)})
    except Exception as err:  # noqa: BLE001
        conn.rollback()
        print(f"[indexnow] cron failed: {type(err).__name__}: {err}")
        return jsonify({'success': False, 'error': 'indexnow failed'}), 500
    finally:
        conn.close()


@public_bp.route('/sitemap.xml', methods=['GET'])
def get_sitemap():
    """
    Generate and serve sitemap.xml for all brand pages
    Public endpoint - no auth required
    """
    try:
        from datetime import datetime

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        # Fetch all public brands with slugs
        cursor.execute('''
            SELECT slug, updated_at
            FROM brands
            WHERE slug IS NOT NULL
            AND is_public = true
            ORDER BY updated_at DESC
        ''')
        brands = cursor.fetchall()

        cursor.close()
        conn.close()

        # Build sitemap XML
        sitemap_xml = '''<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
'''

        # Add homepage
        sitemap_xml += f'''  <url>
    <loc>https://newcollab.co/</loc>
    <lastmod>{datetime.now().strftime('%Y-%m-%d')}</lastmod>
    <changefreq>daily</changefreq>
    <priority>1.0</priority>
  </url>
'''

        # Add directory page
        sitemap_xml += f'''  <url>
    <loc>https://newcollab.co/directory</loc>
    <lastmod>{datetime.now().strftime('%Y-%m-%d')}</lastmod>
    <changefreq>daily</changefreq>
    <priority>0.9</priority>
  </url>
'''

        # Add all brand pages
        for brand in brands:
            last_mod = brand['updated_at'].strftime('%Y-%m-%d') if brand.get('updated_at') else datetime.now().strftime('%Y-%m-%d')
            sitemap_xml += f'''  <url>
    <loc>https://newcollab.co/brand/{brand['slug']}</loc>
    <lastmod>{last_mod}</lastmod>
    <changefreq>weekly</changefreq>
    <priority>0.8</priority>
  </url>
'''

        sitemap_xml += '</urlset>'

        # Return XML with proper content type
        return Response(sitemap_xml, mimetype='application/xml')

    except Exception as e:
        print(f"Error generating sitemap: {str(e)}")
        return jsonify({'error': 'Failed to generate sitemap'}), 500


@public_bp.route('/submit-brands-to-indexnow', methods=['POST'])
def submit_all_brands_to_indexnow():
    """
    Submit all brand pages to IndexNow for indexing
    Can be called manually to update search engines

    Optional: Add CRON_SECRET header for authentication
    """
    # Optional authentication
    cron_secret = os.getenv('CRON_SECRET')
    if cron_secret:
        provided_secret = request.headers.get('X-Cron-Secret')
        if provided_secret != cron_secret:
            return jsonify({'error': 'Unauthorized'}), 401

    try:
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        # Get all public brand slugs
        cursor.execute('''
            SELECT slug
            FROM brands
            WHERE slug IS NOT NULL
            AND is_public = true
        ''')
        brands = cursor.fetchall()

        cursor.close()
        conn.close()

        # Build URLs
        brand_urls = [f"https://newcollab.co/brand/{b['slug']}" for b in brands]

        # Add key pages
        key_pages = [
            'https://newcollab.co/',
            'https://newcollab.co/directory'
        ]

        all_urls = key_pages + brand_urls

        # Submit to IndexNow in batches (max 10,000 URLs per request)
        batch_size = 1000
        success_count = 0
        total_batches = (len(all_urls) + batch_size - 1) // batch_size

        for i in range(0, len(all_urls), batch_size):
            batch = all_urls[i:i + batch_size]
            if submit_to_indexnow(batch):
                success_count += len(batch)

        return jsonify({
            'success': True,
            'message': f'Submitted {success_count}/{len(all_urls)} URLs to IndexNow',
            'total_urls': len(all_urls),
            'brand_pages': len(brand_urls),
            'key_pages': len(key_pages),
            'batches': total_batches
        }), 200

    except Exception as e:
        print(f"Error submitting brands to IndexNow: {str(e)}")
        return jsonify({'error': 'Failed to submit to IndexNow'}), 500
