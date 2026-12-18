"""Atlas API (services.atlas): brand eligibility for the whole directory.

GET|POST /api/atlas/cron/recompute       cron auth: recompute every brand's level (duplicates, inbox, safety), then
                                         upgrade one support@-only brand's contact (services.atlas.upgrade)
GET|POST /api/atlas/cron/publish         cron auth: hourly autopublish of high-confidence drafts
GET      /api/admin/atlas/summary        admin: published brands by level, contact kind, top reasons + examples
GET      /api/admin/atlas/brand/<id>     admin: one brand's level and reasons
POST     /api/admin/atlas/recompute      admin: recompute now (after a bulk edit)
"""

from flask import Blueprint, jsonify

from routes.admin_brands import admin_required

atlas_bp = Blueprint("atlas", __name__)


def _conn():
    from pr_crm_routes import get_db_connection
    return get_db_connection()


def _run_recompute(upgrade: bool = False):
    from routes.polly import json_safe
    from services.atlas import recompute

    conn = _conn()
    try:
        out = recompute(conn)
        if upgrade:  # hourly cron: also try to give one support@-only brand a creator/marketing inbox
            try:
                from services.atlas import upgrade as up
                out["contact_upgrade"] = up.run(conn)
            except Exception as err:  # noqa: BLE001 -- the recompute already succeeded
                conn.rollback()
                out["contact_upgrade"] = {"error": f"{type(err).__name__}: {err}"[:200]}
        return jsonify({"success": True, **json_safe(out)})
    finally:
        conn.close()


@atlas_bp.route("/api/atlas/cron/recompute", methods=["GET", "POST"])
def cron_recompute():
    from services.admin_auth import cron_request_ok

    if not cron_request_ok():
        return jsonify({"success": False, "error": "unauthorized"}), 401
    return _run_recompute(upgrade=True)


@atlas_bp.route("/api/atlas/cron/shopify", methods=["GET", "POST"])
def cron_shopify():
    """Next slice of the Tranco top-1M: Shopify consumer brands to Atlas intake as drafts (services.atlas.shopify_source)."""
    from routes.polly import json_safe
    from services.admin_auth import cron_request_ok
    from services.atlas.shopify_source import run

    if not cron_request_ok():
        return jsonify({"success": False, "error": "unauthorized"}), 401
    conn = _conn()
    try:
        return jsonify({"success": True, **json_safe(run(conn))})
    finally:
        conn.close()


@atlas_bp.route("/api/atlas/cron/publish", methods=["GET", "POST"])
def cron_publish():
    """Hourly autopublish (services.brand_autopublish): new brands reach creators through the day, not only in the
    twice-daily hotlist run. Hunter spend stays inside the "publish" share of the Atlas budget."""
    from routes.polly import json_safe
    from services import brand_autopublish
    from services.admin_auth import cron_request_ok

    if not cron_request_ok():
        return jsonify({"success": False, "error": "unauthorized"}), 401
    conn = _conn()
    try:
        return jsonify({"success": True, **json_safe(brand_autopublish.run(conn, budget=200.0, others=80))})
    finally:
        conn.close()


@atlas_bp.route("/api/admin/atlas/recompute", methods=["POST"])
@admin_required
def admin_recompute():
    return _run_recompute()


@atlas_bp.route("/api/admin/atlas/summary", methods=["GET"])
@admin_required
def admin_summary():
    from routes.polly import json_safe
    from services.atlas import summary

    conn = _conn()
    try:
        return jsonify({"success": True, **json_safe(summary(conn))})
    finally:
        conn.close()


@atlas_bp.route("/api/admin/atlas/brand/<int:brand_id>", methods=["GET"])
@admin_required
def admin_brand(brand_id):
    from routes.polly import json_safe
    from services.atlas import level_of

    conn = _conn()
    try:
        row = level_of(conn, brand_id)
        if not row:
            return jsonify({"success": False, "error": "not computed yet"}), 404
        return jsonify({"success": True, "eligibility": json_safe(row)})
    finally:
        conn.close()


# --- Intake (workers: Hermes, scrapers, imports) -------------------------------------------------------------------
# Worker auth is its own key (ATLAS_INTAKE_KEY, header X-Atlas-Key), separate from admin and cron secrets, so a
# scraper box never holds admin or database credentials.

def _worker_ok():
    import hmac
    import os

    from flask import request

    key = os.getenv("ATLAS_INTAKE_KEY") or ""
    given = request.headers.get("X-Atlas-Key") or ""
    return bool(key) and hmac.compare_digest(key, given)


@atlas_bp.route("/api/atlas/intake", methods=["POST"])
def intake():
    """Body: {"source": "meta_ads_library", "brands": [{brand_name, website, contact_email, instagram_handle,
    tiktok_handle, description, hero_product, category, source_ref, idempotency_key, ...scraper fields}]}
    (or a single brand object with "source"). Up to 100 brands per call."""
    import os

    from flask import request

    from routes.polly import json_safe
    from services.atlas.intake import submit_batch

    if not os.getenv("ATLAS_INTAKE_KEY"):
        return jsonify({"success": False, "error": "intake not configured (ATLAS_INTAKE_KEY)"}), 503
    if not _worker_ok():
        return jsonify({"success": False, "error": "unauthorized"}), 401
    body = request.get_json(silent=True) or {}
    source = str(body.get("source") or "").strip()
    items = body.get("brands") if isinstance(body.get("brands"), list) else [body]
    conn = _conn()
    try:
        out = submit_batch(conn, items, source)
        return jsonify({"success": True, **json_safe(out)})
    finally:
        conn.close()


@atlas_bp.route("/api/atlas/intake/known-sites", methods=["GET"])
def intake_known_sites():
    """Site keys of every brand we have, so a scraper skips them before spending on them."""
    from services.atlas.intake import known_sites

    if not _worker_ok():
        return jsonify({"success": False, "error": "unauthorized"}), 401
    conn = _conn()
    try:
        sites = known_sites(conn)
        return jsonify({"success": True, "count": len(sites), "sites": sites})
    finally:
        conn.close()
