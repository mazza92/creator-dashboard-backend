"""Creator intro video API (session-authenticated creator).

GET    /api/creator/intro             {success, intro: Intro|null, script: {takes: [Take x3]}}
POST   /api/creator/intro/upload-url  {slot, mime, batch?} -> {success, upload_url, public_url, batch}
PUT    /api/creator/intro             {takes: [{n, video_url, poster_url, mime, duration_ms} x3], thumb_url}
DELETE /api/creator/intro             deletes the row and its files
GET|POST /api/creator/intro/cron/captions   cron (CRON_SECRET): Gemini transcripts per take

See services/creator_intro.py.
"""

from flask import Blueprint, jsonify, request, session

from services import creator_intro as ci

creator_intro_bp = Blueprint("creator_intro", __name__, url_prefix="/api/creator/intro")


def _auth():
    """(creator_id, conn). Session creator_id / JWT first, then the onboarding session's user_id."""
    from pr_crm_routes import get_creator_id_from_session, get_db_connection
    creator_id = None
    try:
        creator_id = get_creator_id_from_session()
    except Exception:
        creator_id = None
    conn = None
    if not creator_id and session.get("user_id"):
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("SELECT id FROM creators WHERE user_id = %s", (session.get("user_id"),))
        row = cur.fetchone()
        creator_id = (row.get("id") if isinstance(row, dict) else row[0]) if row else None
    if not creator_id:
        if conn:
            conn.close()
        return None, None
    return int(creator_id), conn or get_db_connection()


def _unauthorized():
    return jsonify({"success": False, "error": "unauthorized"}), 401


@creator_intro_bp.route("", methods=["GET"])
def get_intro():
    creator_id, conn = _auth()
    if not creator_id:
        return _unauthorized()
    try:
        # creator_id lets the recorder keep unsaved takes on the device per account (shared phones).
        return jsonify({"success": True, "creator_id": creator_id, "intro": ci.get_intro(conn, creator_id),
                        "script": ci.script_for(conn, creator_id)})
    finally:
        conn.close()


@creator_intro_bp.route("/upload-url", methods=["POST"])
def upload_url():
    creator_id, conn = _auth()
    if not creator_id:
        return _unauthorized()
    conn.close()
    body = request.get_json(silent=True) or {}
    try:
        out = ci.signed_upload(creator_id, str(body.get("slot") or ""), str(body.get("mime") or "").lower(),
                               batch=body.get("batch"))
    except ValueError as err:
        return jsonify({"success": False, "error": str(err)}), 400
    except Exception as err:
        print(f"[creator_intro] upload-url failed creator={creator_id}: {err}")
        return jsonify({"success": False, "error": "upload_unavailable"}), 502
    return jsonify({"success": True, **out})


@creator_intro_bp.route("", methods=["PUT"])
def put_intro():
    creator_id, conn = _auth()
    if not creator_id:
        return _unauthorized()
    body = request.get_json(silent=True) or {}
    try:
        intro = ci.save_intro(conn, creator_id, body.get("takes"), body.get("thumb_url"))
        return jsonify({"success": True, "intro": intro})
    except ValueError as err:
        conn.rollback()
        return jsonify({"success": False, "error": str(err)}), 400
    finally:
        conn.close()


@creator_intro_bp.route("", methods=["DELETE"])
def delete_intro():
    creator_id, conn = _auth()
    if not creator_id:
        return _unauthorized()
    try:
        ci.delete_intro(conn, creator_id)
        return jsonify({"success": True})
    finally:
        conn.close()


@creator_intro_bp.route("/cron/captions", methods=["GET", "POST"])
def cron_captions():
    """Every 5 minutes: transcribe up to ~10 takes of freshly saved intros with Gemini (captions overlay)."""
    from pr_crm_routes import get_db_connection
    from services.admin_auth import cron_request_ok

    if not cron_request_ok():
        return jsonify({"success": False, "error": "unauthorized"}), 401
    try:
        limit = max(1, min(30, int(request.args.get("limit") or ci.CAPTION_TAKES_PER_RUN)))
    except (TypeError, ValueError):
        limit = ci.CAPTION_TAKES_PER_RUN
    conn = get_db_connection()
    try:
        return jsonify({"success": True, **ci.run_captions(conn, max_takes=limit)})
    except Exception as err:
        conn.rollback()
        print(f"[creator_intro] captions cron error: {err}")
        return jsonify({"success": False, "error": "captions run failed"}), 500
    finally:
        conn.close()
