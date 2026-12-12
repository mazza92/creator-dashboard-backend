"""Local pitching API (/api/local/*): the welcome tour, the creator's city, spots near them, local pitch drafts.

A drafted local pitch is stored in Polly's pitch outbox under the spot's brand id, so the existing
POST /api/polly/pitch/send sends it from the creator's Gmail and the Tracker / follow-ups pick it up.
"""
from flask import Blueprint, jsonify, request

local_bp = Blueprint("local", __name__, url_prefix="/api/local")


def _creator():
    from routes.polly import _creator_auth
    return _creator_auth()


def _ready(conn):
    from services import local_spots as ls
    ls.ensure_schema(conn)  # once per process, and only creates what's missing


def _json_safe(data):
    from services.polly import json_safe
    return json_safe(data)


def _with_creator(fn):
    """Auth + connection + schema for every creator route."""
    def wrapper(*args, **kwargs):
        creator_id, conn, _c = _creator()
        if not creator_id:
            return jsonify({"success": False, "error": "Authentication required"}), 401
        try:
            _ready(conn)
            return fn(conn, creator_id, *args, **kwargs)
        except ValueError as err:
            conn.rollback()
            return jsonify({"success": False, "error": str(err)}), 400
        except Exception as err:  # noqa: BLE001
            conn.rollback()
            print(f"[local] {fn.__name__} failed: {type(err).__name__}: {err}")
            return jsonify({"success": False, "error": "Something went wrong. Try again."}), 500
        finally:
            conn.close()
    wrapper.__name__ = fn.__name__
    return wrapper


@local_bp.route("/summary", methods=["GET"])
@_with_creator
def get_summary(conn, creator_id):
    from services import local_spots as ls
    place = ls.creator_place(conn, creator_id)
    return jsonify({"success": True, **_json_safe(ls.summary(conn, place))})


@local_bp.route("/cities", methods=["GET"])
@_with_creator
def get_cities(conn, creator_id):
    from services import local_spots as ls
    out = ls.city_suggestions(conn, request.args.get("q") or "", ls.country_code(request.args.get("country") or ""))
    return jsonify({"success": True, "cities": _json_safe(out)})


@local_bp.route("/places", methods=["GET"])
@_with_creator
def get_places(conn, creator_id):
    """Before typing: the popular places for their country and every metro we're live in."""
    from services import local_spots as ls
    country = ls.country_code(request.args.get("country") or "")
    return jsonify({"success": True, "popular": _json_safe(ls.city_suggestions(conn, "", country, limit=8)),
                    "live": _json_safe(ls.live_metros(conn, country))})


@local_bp.route("/nearest", methods=["GET"])
@_with_creator
def get_nearest(conn, creator_id):
    """'Use my location': the closest neighbourhood with spots (the coordinates are not stored)."""
    from services import local_spots as ls
    try:
        lat, lng = float(request.args.get("lat")), float(request.args.get("lng"))
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "lat and lng required"}), 400
    place = ls.nearest_place(conn, lat, lng)
    return jsonify({"success": True, "place": _json_safe(place),
                    "live": [] if place else _json_safe(ls.live_metros(conn))})


@local_bp.route("/location", methods=["POST"])
@_with_creator
def post_location(conn, creator_id):
    from services import local_spots as ls
    body = request.get_json(silent=True) or {}
    saved = ls.save_location(conn, creator_id, country=str(body.get("country") or ""), city=str(body.get("city") or ""))
    place = ls.creator_place(conn, creator_id)
    found = ls.search(conn, place, limit=8, with_images_only=True)
    return jsonify({"success": True, **_json_safe(saved), "counts": found["counts"],
                    "reachable": sum(found["counts"].values()), "preview": _json_safe(found["spots"][:4]),
                    "min_to_promise": ls.MIN_SPOTS_TO_PROMISE})


@local_bp.route("/tour/seen", methods=["POST"])
@_with_creator
def post_tour_seen(conn, creator_id):
    from services import local_spots as ls
    body = request.get_json(silent=True) or {}
    ls.mark_tour_seen(conn, creator_id, notify=True if body.get("notify") else None)
    return jsonify({"success": True})


@local_bp.route("/card/hide", methods=["POST"])
@_with_creator
def post_card_hide(conn, creator_id):
    from services import local_spots as ls
    ls.hide_card(conn, creator_id)
    return jsonify({"success": True})


@local_bp.route("/spots", methods=["GET"])
@_with_creator
def get_spots(conn, creator_id):
    from services import local_spots as ls
    place = ls.resolve_place(conn, ls.creator_place(conn, creator_id))

    def num(key):
        try:
            return float(request.args.get(key)) if request.args.get(key) not in (None, "") else None
        except ValueError:
            return None
    radius_mi = num("radius_mi")
    found = ls.search(conn, place, category=str(request.args.get("category") or ""), lat=num("lat"), lng=num("lng"),
                      radius_km=(radius_mi / 0.621371) if radius_mi else ls.DEFAULT_RADIUS_KM, limit=60)
    return jsonify({"success": True, **_json_safe(found), "city": place.get("city") or "",
                    "categories": [{"key": k, "label": ls.CATEGORY_LABELS[k]} for k in ls.CATEGORIES],
                    **ls.allowance(conn, place)})


@local_bp.route("/pitch/draft", methods=["POST"])
@_with_creator
def post_pitch_draft(conn, creator_id):
    """{spot_id, offer?}: the local pitch for one spot, stored for Send. A new spot uses one free local pitch."""
    from services import local_pitch as lp
    from services import local_spots as ls
    from services.polly import build_mailto
    from services.polly_memory import load_thread, save_notes

    body = request.get_json(silent=True) or {}
    try:
        spot_id = int(body.get("spot_id") or 0)
    except (TypeError, ValueError):
        spot_id = 0
    spot = ls.load_spot(conn, spot_id) if spot_id else None
    if not spot:
        return jsonify({"success": False, "error": "Spot not found"}), 404
    place = ls.creator_place(conn, creator_id)
    allow = ls.allowance(conn, place)
    if not allow["pro"] and not allow["free_left"] and not ls.already_pitched(conn, creator_id, spot_id):
        return jsonify({"success": False, "paywall": True, **allow,
                        "error": "You've used your free local pitches."}), 402
    pitch = lp.write(spot, place, offer=str(body.get("offer") or "") or None)
    problems = lp.issues(pitch)
    if problems:
        print(f"[local] pitch issues for spot {spot_id}: {problems}")
        return jsonify({"success": False, "error": "Could not write this pitch. Try another spot."}), 422
    # Same rule as brands (services.verification): a creator still being verified reads and edits the pitch, but
    # gets no inbox, no mailto and no DM to send, and nothing is spent or recorded.
    from services.verification import MESSAGE as VERIFY_MESSAGE, is_unverified
    if is_unverified(conn, creator_id):
        return jsonify({"success": True, "verification_locked": True, "message": VERIFY_MESSAGE, "pitch": {
            "brand_id": None, "brand_name": spot["name"], "email": "", "subject": pitch["subject"],
            "body": pitch["body"], "local": True, "spot_id": spot_id, "followup": pitch["followup"], "dm": "",
            "instagram": "", "mailto": None, "locked": "verification",
        }, "offer": pitch["offer"], "gmail_connected": False, **ls.allowance(conn, place)})
    brand_id = ls.promote(conn, spot)
    ls.record_pitch(conn, creator_id, spot, brand_id, pitch["offer"]["kind"])
    email = spot.get("contact_email") or spot.get("email") or ""
    card = {"brand_id": brand_id, "brand_name": spot["name"], "email": email, "subject": pitch["subject"],
            "body": pitch["body"], "local": True, "spot_id": spot_id}
    if email:
        notes = load_thread(conn, creator_id).get("notes") or {}
        outbox = dict(notes.get("pitch_outbox") or {})
        current = outbox.get(str(brand_id))
        if not (isinstance(current, dict) and current.get("sent_at")):
            outbox.pop(str(brand_id), None)
            outbox[str(brand_id)] = {k: card[k] for k in ("brand_id", "brand_name", "email", "subject", "body")}
            notes["pitch_outbox"] = dict(list(outbox.items())[-10:])
            save_notes(conn, creator_id, notes)
    gmail = False
    try:
        from services.polly_autopilot import gmail_connected_at
        gmail = bool(gmail_connected_at(conn, creator_id))
    except Exception as err:  # noqa: BLE001
        print(f"[local] gmail check skipped: {err}")
        conn.rollback()
    return jsonify({"success": True, "pitch": {
        **card, "followup": pitch["followup"], "dm": pitch["dm"],
        "instagram": spot.get("instagram") or "",
        "mailto": build_mailto(email, pitch["subject"], pitch["body"]) if email else None,
    }, "offer": pitch["offer"], "gmail_connected": gmail, **ls.allowance(conn, place)})


@local_bp.route("/cron/enrich", methods=["GET", "POST"])
def cron_enrich():
    """Every 5 minutes: real logos, photos and contact emails for the next spots (metros with creators first)."""
    from routes.polly import _cron_authorized
    if not _cron_authorized():
        return jsonify({"success": False, "error": "unauthorized"}), 401
    from pr_crm_routes import get_db_connection
    from services import local_spots as ls
    conn = get_db_connection()
    try:
        ls.ensure_schema(conn)
        imported = ls.import_bundle(conn)
        if imported:  # the first run after a deploy with new spots only loads them
            return jsonify({"success": True, "imported": imported})
        limit = min(int(request.args.get("limit") or 30), 80)
        return jsonify({"success": True, **ls.enrich_batch(conn, limit=limit, workers=10)})
    except Exception as err:  # noqa: BLE001
        conn.rollback()
        print(f"[local] cron enrich failed: {err}")
        return jsonify({"success": False, "error": "enrich failed"}), 500
    finally:
        conn.close()
