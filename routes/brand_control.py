"""Brand control room API (services.brand_control), admin only.

GET  /api/admin/brand-control/overview            systems status, funnel, sources, Atlas, publishing, budget, alerts
GET  /api/admin/brand-control/review              curated ready to publish, brand leads, duplicates, hidden brands
GET  /api/admin/brand-control/brands              brand list: q, status, level, source, missing, kind, sort, page
GET  /api/admin/brand-control/brand/<id>          one brand's whole story
POST /api/admin/brand-control/brand/<id>/decide   {"action": "approve" | "reject" | "clear", "note": "..."}
"""

from flask import Blueprint, jsonify, request, session

from routes.admin_brands import admin_required

brand_control_bp = Blueprint("brand_control", __name__, url_prefix="/api/admin/brand-control")


def _with_conn(fn):
    from pr_crm_routes import get_db_connection
    from routes.polly import json_safe

    conn = get_db_connection()
    try:
        out = fn(conn)
        if isinstance(out, tuple):
            return out
        return jsonify({"success": True, **json_safe(out)})
    finally:
        conn.close()


@brand_control_bp.route("/overview", methods=["GET"])
@admin_required
def overview():
    from services import brand_control as bc
    return _with_conn(bc.overview)


@brand_control_bp.route("/review", methods=["GET"])
@admin_required
def review():
    from services import brand_control as bc
    return _with_conn(bc.review)


@brand_control_bp.route("/brands", methods=["GET"])
@admin_required
def brands():
    from services import brand_control as bc

    a = request.args
    return _with_conn(lambda conn: bc.search_brands(
        conn, q=a.get("q", ""), status=a.get("status", ""), level=a.get("level", ""), source=a.get("source", ""),
        missing=a.get("missing", ""), kind=a.get("kind", ""), sort=a.get("sort", "newest"),
        page=a.get("page", 1, type=int), per=a.get("per", 50, type=int)))


@brand_control_bp.route("/brand/<int:brand_id>", methods=["GET"])
@admin_required
def brand(brand_id):
    from services import brand_control as bc

    def go(conn):
        data = bc.history(conn, brand_id)
        return data if data else (jsonify({"success": False, "error": "not found"}), 404)
    return _with_conn(go)


@brand_control_bp.route("/brand/<int:brand_id>/decide", methods=["POST"])
@admin_required
def decide(brand_id):
    from services import brand_control as bc

    body = request.get_json(silent=True) or {}
    action = str(body.get("action") or "")
    note = (str(body.get("note") or "").strip()[:500]) or None

    def go(conn):
        try:
            return bc.decide(conn, brand_id, action, note=note, by=str(session.get("user_id") or "admin-token"))
        except ValueError as err:
            return jsonify({"success": False, "error": str(err)}), 400
    return _with_conn(go)
