"""Onboarding revamp API (/api/user/onboarding/*): play back what we learned, show the first brands, never-pitch.
Logic lives in services.onboarding_preview."""
from flask import Blueprint, jsonify, request, session

onboarding_preview_bp = Blueprint("onboarding_preview", __name__, url_prefix="/api/user/onboarding")


def _conn():
    from pr_crm_routes import get_db_connection
    return get_db_connection()


def _creator_id(conn, user_id):
    cur = conn.cursor()
    cur.execute("SELECT id FROM creators WHERE user_id = %s", (user_id,))
    row = cur.fetchone()
    return int(row[0] if not isinstance(row, dict) else row["id"]) if row else None


def _safe(data):
    from services.polly import json_safe
    return json_safe(data)


@onboarding_preview_bp.route("/preview", methods=["GET"])
def preview_route():
    user_id = session.get("user_id")
    if not user_id:
        return jsonify({"success": False, "error": "Not authenticated"}), 401
    from services import onboarding_preview as op
    conn = _conn()
    try:
        return jsonify(_safe({"success": True, **op.preview(conn, int(user_id))}))
    except Exception as err:  # noqa: BLE001
        conn.rollback()
        print(f"[onboarding] preview failed user={user_id}: {type(err).__name__}: {err}")
        return jsonify({"success": False, "error": "Preview unavailable"}), 500
    finally:
        conn.close()


@onboarding_preview_bp.route("/first-brands", methods=["GET"])
def first_brands_route():
    user_id = session.get("user_id")
    if not user_id:
        return jsonify({"success": False, "error": "Not authenticated"}), 401
    from services import onboarding_preview as op
    conn = _conn()
    try:
        cid = _creator_id(conn, user_id)
        if not cid:
            return jsonify({"success": True, "brands": []})
        n = max(1, min(int(request.args.get("n") or 4), 8))
        return jsonify(_safe({"success": True, "brands": op.first_brands(conn, cid, n=n)}))
    except Exception as err:  # noqa: BLE001
        conn.rollback()
        print(f"[onboarding] first-brands failed user={user_id}: {type(err).__name__}: {err}")
        return jsonify({"success": True, "brands": []})
    finally:
        conn.close()


@onboarding_preview_bp.route("/pass-brand", methods=["POST"])
def pass_brand_route():
    user_id = session.get("user_id")
    if not user_id:
        return jsonify({"success": False, "error": "Not authenticated"}), 401
    from services import onboarding_preview as op
    try:
        brand_id = int((request.get_json(silent=True) or {}).get("brand_id") or 0)
    except (TypeError, ValueError):
        brand_id = 0
    if not brand_id:
        return jsonify({"success": False, "error": "brand_id required"}), 400
    conn = _conn()
    try:
        cid = _creator_id(conn, user_id)
        if cid:
            op.pass_brand(conn, cid, brand_id)
        return jsonify({"success": True})
    finally:
        conn.close()


@onboarding_preview_bp.route("/never-pitch", methods=["POST"])
def never_pitch_route():
    user_id = session.get("user_id")
    if not user_id:
        return jsonify({"success": False, "error": "Not authenticated"}), 401
    from services import onboarding_preview as op
    cats = (request.get_json(silent=True) or {}).get("categories") or []
    conn = _conn()
    try:
        cid = _creator_id(conn, user_id)
        saved = op.set_never_pitch(conn, cid, cats if isinstance(cats, list) else []) if cid else []
        return jsonify({"success": True, "categories": saved})
    finally:
        conn.close()
