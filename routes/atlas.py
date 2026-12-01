"""Atlas API (services.atlas): brand eligibility for the whole directory.

GET|POST /api/atlas/cron/recompute       cron auth: recompute every brand's level (duplicates, inbox, safety)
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


def _run_recompute():
    from routes.polly import json_safe
    from services.atlas import recompute

    conn = _conn()
    try:
        return jsonify({"success": True, **json_safe(recompute(conn))})
    finally:
        conn.close()


@atlas_bp.route("/api/atlas/cron/recompute", methods=["GET", "POST"])
def cron_recompute():
    from services.admin_auth import cron_request_ok

    if not cron_request_ok():
        return jsonify({"success": False, "error": "unauthorized"}), 401
    return _run_recompute()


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
