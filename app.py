import os
import sys
from dotenv import load_dotenv
load_dotenv(os.path.join(os.path.dirname(__file__), '.env'))

def _reconfigure_stdio():
    """Windows cp1252 consoles crash on emoji in request logs (💡 in campaign HTML)."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding='utf-8', errors='replace')
        except Exception:
            pass

_reconfigure_stdio()

import psycopg2
from psycopg2 import OperationalError
from psycopg2.extras import RealDictCursor
from psycopg2.pool import SimpleConnectionPool
import stripe
from flask import Flask, jsonify, request, session, make_response, redirect
from google.oauth2 import id_token
from google.auth.transport.requests import Request
from flask_session import Session
import requests
from flask_cors import CORS
from werkzeug.utils import secure_filename
from werkzeug.exceptions import HTTPException
from urllib.parse import urlparse, quote
import time
from datetime import timedelta, timezone
import datetime
import bcrypt
from supabase import create_client, Client
import traceback
import json
import uuid
import hashlib
import logging
import jwt as pyjwt
import jwt.exceptions
from services.login_help import GOOGLE_PASSWORD_PREFIX, GOOGLE_ACCOUNT_LOGIN_ERROR, is_google_only_password
from flask_jwt_extended import JWTManager, create_access_token, set_access_cookies, jwt_required, get_jwt_identity, decode_token
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from jinja2 import Environment, FileSystemLoader
from markupsafe import Markup, escape
import decimal
import redis
from redis.exceptions import ConnectionError, AuthenticationError
import re
from retry import retry
import pusher
from flask import Flask, request, jsonify, session
from subscription_routes import subscription_bp
from pr_crm_routes import pr_crm
from routes.polly import polly_bp
from routes.signup_attribution import signup_attribution_bp
from routes.polly_autopilot import autopilot_bp
from routes.creator_tracker import tracker_bp
from routes.daily_brief import brief_bp
from routes.creator_intro import creator_intro_bp
from routes.integrations import integrations_bp, wellknown_bp
from brand_apply_routes import brand_apply_bp
from brand_pr_roster_routes import brand_pr_roster_bp, admin_brand_pr_bp
from brand_billing_routes import brand_billing_bp
from opportunities_routes import opportunities_bp
from media_kit_routes import media_kit_bp
from portfolio_routes import portfolio_bp
from public_routes import public_bp
from pool_routes import pool_bp
# from marketplace_routes import marketplace_bp  # Disabled - using inline endpoint instead (newer schema)
from indexnow_routes import indexnow_bp
from email_cron_routes import email_cron_bp
from lifecycle_email_routes import lifecycle_email_bp
from lifecycle_email_engine import trigger_welcome_email
from social_verification_routes import (
    social_verification_bp,
    should_block_auth_for_region,
    is_request_from_restricted_region,
    apply_pending_oauth_to_creator,
)
from account_routes import account_bp
from services import creator_country
from services.creator_country import CountryError
from routes.admin_pr_hunter import admin_pr_hunter_bp
from routes.admin_brands import admin_brands_bp
from routes.admin_reports import admin_reports_bp
from routes.admin_email import admin_email_bp
from routes.brand_pipeline import brand_pipeline_bp
from routes.brand_scan import brand_scan_bp
from routes.brand_workspace import brand_workspace_bp, init_brand_workspace
from routes.admin_creators import admin_creators_bp
from routes.ugc_program import ugc_program_bp
from routes.ugc_supply import ugc_supply_bp
from routes.resend_webhooks import resend_webhooks_bp
from content_submission_routes import content_hub_bp
from routes.local import local_bp
from creator_approval_routes import creator_approval_bp, init_approval_routes

# In-house social scrapers for profile image extraction
try:
    from services.inhouse_social_scraper import scrape_instagram, scrape_tiktok, InHouseScrapeError
except ImportError:
    scrape_instagram = None
    scrape_tiktok = None
    InHouseScrapeError = Exception

# PR-Ready: optional local/feature flag — never crash prod if modules aren't deployed
try:
    from pr_ready_routes import pr_ready_bp
except Exception as exc:
    print(f"[startup] pr_ready_bp unavailable: {exc}")
    pr_ready_bp = None

# Initialize Flask app
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
app = Flask(__name__)

# Close DB connections a request opened and left open (pooler hit its 200-client limit on Dec 11).
from services.db_request_scope import install as _install_db_request_scope
_install_db_request_scope(app)
app.logger.setLevel(logging.INFO)

# Flask Session and JWT Configuration
app.config['SECRET_KEY'] = os.getenv('FLASK_SECRET_KEY')
if not app.config['SECRET_KEY']:
    raise ValueError("FLASK_SECRET_KEY not set in environment")
app.config['JWT_SECRET_KEY'] = os.getenv('JWT_SECRET_KEY')
if not app.config['JWT_SECRET_KEY']:
    raise ValueError("JWT_SECRET_KEY not set in environment")
# Detect if we're running in production or development
is_production = os.getenv('FLASK_ENV') == 'production' or os.getenv('VERCEL_ENV') == 'production'

app.config['SESSION_TYPE'] = 'redis'
app.config['SESSION_PERMANENT'] = True
app.config['SESSION_USE_SIGNER'] = False
# Must outlast onboarding drop-off. 1 hour caused Redis to expire while the
# browser still sent the cookie, so later /profile + scrape saw an empty SID.
# Flask-Session 0.5 re-saves the session (and its Redis TTL + cookie expiry) on every request, so this is how long a
# creator stays signed in after their LAST visit. 7 days logged out anyone who checked in less than weekly;
# consumer apps keep people signed in 30-90 days.
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(days=30)
app.config['SESSION_REFRESH_EACH_REQUEST'] = False  # CRITICAL: Don't refresh TTL on every request (saves Redis ops)
# Production uses HTTPS with Secure cookies, development uses HTTP without
app.config['SESSION_COOKIE_SECURE'] = is_production
app.config['SESSION_COOKIE_HTTPONLY'] = True
# Production sets domain for cross-subdomain, development leaves it unset for localhost
app.config['SESSION_COOKIE_DOMAIN'] = '.newcollab.co' if is_production else None
# Production uses SameSite=None for cross-subdomain, development uses Lax (works with CRA proxy)
# Chrome rejects SameSite=None without Secure=True, so we use Lax in dev
app.config['SESSION_COOKIE_SAMESITE'] = 'None' if is_production else 'Lax'
app.config['SESSION_COOKIE_NAME'] = 'session'
app.config['SESSION_KEY_PREFIX'] = 'session:'
app.config['SESSION_SERIALIZATION_FORMAT'] = 'json'
app.config['JWT_TOKEN_LOCATION'] = ['cookies']
app.config['JWT_COOKIE_SECURE'] = is_production
app.config['JWT_COOKIE_HTTPONLY'] = True
app.config['JWT_COOKIE_SAMESITE'] = 'None' if is_production else 'Lax'

app.logger.info(f"🔧 Cookie config: is_production={is_production}, SECURE={app.config['SESSION_COOKIE_SECURE']}, DOMAIN={app.config['SESSION_COOKIE_DOMAIN']}, SAMESITE={app.config['SESSION_COOKIE_SAMESITE']}")
app.config['JWT_ACCESS_TOKEN_EXPIRES'] = timedelta(minutes=30)
app.config['JWT_REFRESH_TOKEN_EXPIRES'] = timedelta(days=7)
app.config['JWT_COOKIE_CSRF_PROTECT'] = True


# Redis connection with retry logic
@retry((ConnectionError, AuthenticationError), tries=3, delay=5, backoff=2)
def init_redis():
    redis_url = os.getenv('REDIS_URL')
    # Never log full URL (contains password)
    app.logger.info(f"🟢 REDIS_URL host: {(redis_url or '').split('@')[-1] if redis_url else 'MISSING'}")
    if not redis_url:
        raise ValueError("REDIS_URL not set in environment")
    try:
        # health_check_interval: Upstash/serverless closes idle sockets; ping before reuse
        redis_client = redis.Redis.from_url(
            redis_url,
            decode_responses=False,
            ssl_cert_reqs=None,
            socket_connect_timeout=5,
            socket_timeout=5,
            socket_keepalive=True,
            health_check_interval=30,
            retry_on_timeout=True,
        )
        redis_client.ping()
        app.logger.info("🟢 Redis connection established")
        return redis_client
    except (ConnectionError, AuthenticationError) as e:
        app.logger.error(f"🔥 Redis connection error: {str(e)}")
        raise

try:
    app.config['SESSION_REDIS'] = init_redis()
    Session(app)
    from services.session_guard import guard_empty_sessions
    guard_empty_sessions(app)
    jwt = JWTManager(app)
    app.logger.info("🟢 Session initialized with Redis and JWT")
except Exception as e:
    app.logger.error(f"🔥 Redis initialization error: {str(e)}")
    # In production, fall back to signed cookie sessions if Redis fails
    app.logger.warning("⚠️ Falling back to signed cookie sessions (Redis unavailable)")
    app.config['SESSION_TYPE'] = 'null'  # Use null session to prevent crashes
    Session(app)


# Handle Redis rate limit errors gracefully
@app.after_request
def handle_session_errors(response):
    """Catch Redis rate limit errors and prevent 500 crashes"""
    return response


def _session_cookie_kwargs():
    """Cookie flags that actually stick on app.newcollab.co → api.newcollab.co XHR."""
    kwargs = {
        'max_age': int(app.config['PERMANENT_SESSION_LIFETIME'].total_seconds()),
        'httponly': True,
        'secure': bool(is_production),
        'samesite': 'None' if is_production else 'Lax',
        'path': '/',
    }
    if is_production:
        kwargs['domain'] = '.newcollab.co'
    return kwargs


def _abandon_empty_session():
    """
    Prevent Flask-Session from minting a new empty SID.

    flask-session's Redis save_session always Set-Cookies (should_set_cookie is
    commented out). Unauthenticated GET /profile and OPTIONS then overwrite a
    login cookie that was just set by a parallel /google-signup.
    """
    session.clear()
    session.modified = False


def _establish_auth_session(user_id, role, creator_id=None, brand_id=None):
    session.clear()
    session['user_id'] = user_id
    session['user_role'] = role
    if creator_id is not None:
        session['creator_id'] = creator_id
    if brand_id is not None:
        session['brand_id'] = brand_id
    session.permanent = True
    session.modified = True


def _auth_json_response(payload, status=200):
    response = make_response(jsonify(payload), status)
    response.set_cookie('session', session.sid, **_session_cookie_kwargs())
    return response


def _maybe_restore_user_session_from_redis():
    """
    Best-effort restore when Flask session has no user_id but Redis still has JSON.
    Flask-Session often stores pickle (\\x80...); that is normal — do not error-log it.
    """
    try:
        redis_client = app.config.get('SESSION_REDIS')
        if not redis_client:
            return

        session_id = getattr(session, 'sid', None) or request.cookies.get('session', 'unknown')
        session_key = f"session:{session_id}"
        redis_data = redis_client.get(session_key)
        app.logger.debug(f"🟢 Redis session data for {session_key}: {redis_data}")

        if not redis_data or session.get('user_id'):
            return

        # Pickle payload from Flask-Session — expected; leave it alone
        if isinstance(redis_data, (bytes, bytearray)) and redis_data[:1] == b'\x80':
            app.logger.debug("Redis session is pickle (Flask-Session); skipping JSON restore")
            return

        try:
            raw = redis_data.decode('utf-8') if isinstance(redis_data, (bytes, bytearray)) else redis_data
            session_data = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError, TypeError, AttributeError) as e:
            # Non-JSON / corrupt shell without a logged-in user — clear quietly
            app.logger.info(f"Clearing non-JSON Redis session shell for {session_key}: {e}")
            try:
                redis_client.delete(session_key)
            except Exception:
                pass
            return

        app.logger.debug(f"🟢 Parsed session data: {session_data}")
        if isinstance(session_data, dict) and 'user_id' in session_data:
            for key, value in session_data.items():
                session[key] = value
            session.modified = True
            app.logger.info(f"🟢 Session restored from Redis: {session_data}")
    except Exception as e:
        app.logger.warning(f"Failed to check Redis session: {e}")


def _redis_unavailable_response():
    from flask import jsonify
    return jsonify({
        'error': 'Session service temporarily unavailable. Please refresh and try again.',
        'code': 'REDIS_UNAVAILABLE',
    }), 503


@app.errorhandler(ConnectionError)
def handle_redis_connection_error(error):
    """Upstash often closes idle connections — don't 500 the whole request."""
    app.logger.warning(f"⚠️ Redis connection error (will retry on next request): {error}")
    try:
        # Drop dead pooled sockets so the next request reconnects cleanly
        client = app.config.get('SESSION_REDIS')
        if client is not None:
            client.connection_pool.disconnect()
    except Exception:
        pass
    return _redis_unavailable_response()


@app.errorhandler(Exception)
def handle_redis_errors(error):
    """Catch Redis ResponseError for rate limits + session NoneType fallout."""
    error_str = str(error)
    if 'max requests limit exceeded' in error_str.lower():
        app.logger.error(f"⚠️ Redis rate limit exceeded: {error_str}")
        from flask import jsonify
        return jsonify({
            'error': 'Service temporarily unavailable. Please try again shortly.',
            'code': 'RATE_LIMIT'
        }), 503
    # Flask-Session: open_session failed → session is None → save_session AttributeError
    if isinstance(error, AttributeError) and 'modified' in error_str:
        app.logger.warning(f"⚠️ Session missing after Redis blip: {error}")
        return _redis_unavailable_response()
    if 'Connection closed by server' in error_str or 'Connection reset' in error_str:
        app.logger.warning(f"⚠️ Redis transport error: {error}")
        return _redis_unavailable_response()
    raise error



# Initialize CORS with comprehensive configuration
CORS(app, resources={
    r"/*": {
        "origins": [
            "http://localhost:3000",
            "http://localhost:3001",
            "https://app.newcollab.co",
            "https://newcollab.co",
            "https://www.newcollab.co",
            "https://api.newcollab.co"
        ],
        "methods": ["GET", "POST", "PUT", "DELETE", "OPTIONS", "PATCH"],
        "allow_headers": ["Content-Type", "Authorization", "X-CSRF-Token", "Accept", "X-Admin-Token"],
        "supports_credentials": True,
        "expose_headers": ["Content-Type", "Authorization", "X-CSRF-Token", "Set-Cookie"],
        "max_age": 3600,
        "send_wildcard": False,
        "always_send": True
    }
})

# Register blueprints
app.register_blueprint(account_bp)
app.register_blueprint(subscription_bp)
app.register_blueprint(pr_crm)
app.register_blueprint(polly_bp)
app.register_blueprint(signup_attribution_bp)
app.register_blueprint(autopilot_bp)
app.register_blueprint(tracker_bp)
app.register_blueprint(brief_bp)
app.register_blueprint(creator_intro_bp)
app.register_blueprint(integrations_bp)
app.register_blueprint(brand_scan_bp)
app.register_blueprint(brand_workspace_bp)
init_brand_workspace(_establish_auth_session, _auth_json_response)
app.register_blueprint(wellknown_bp)
app.register_blueprint(brand_apply_bp)
app.register_blueprint(brand_pr_roster_bp)
app.register_blueprint(admin_brand_pr_bp)
app.register_blueprint(brand_billing_bp)
app.register_blueprint(opportunities_bp)
app.register_blueprint(media_kit_bp)
app.register_blueprint(portfolio_bp)
app.register_blueprint(public_bp)
app.register_blueprint(pool_bp)
# app.register_blueprint(marketplace_bp)  # Disabled - using inline endpoint instead (newer schema)
app.register_blueprint(indexnow_bp)
app.register_blueprint(email_cron_bp)
app.register_blueprint(lifecycle_email_bp)
app.register_blueprint(resend_webhooks_bp)
app.register_blueprint(social_verification_bp)
if pr_ready_bp is not None:
    app.register_blueprint(pr_ready_bp)

# Instagram webhook alias route (for Meta Developer Console - matches /api/instagram/webhook)
from social_verification_routes import instagram_webhook, INSTAGRAM_WEBHOOK_VERIFY_TOKEN
@app.route('/api/instagram/webhook', methods=['GET', 'POST'])
def instagram_webhook_alias():
    """Alias route for Instagram webhook at /api/instagram/webhook"""
    return instagram_webhook()

from services.admin_auth import admin_auth_bp
app.register_blueprint(admin_auth_bp)
app.register_blueprint(admin_pr_hunter_bp)
app.register_blueprint(admin_brands_bp)
from routes.admin_brand_quality import admin_brand_quality_bp; app.register_blueprint(admin_brand_quality_bp)
from routes.hotlist import hotlist_bp; app.register_blueprint(hotlist_bp)
from routes.atlas import atlas_bp; app.register_blueprint(atlas_bp)
from routes.brand_control import brand_control_bp; app.register_blueprint(brand_control_bp)
from routes.pulse import pulse_bp; app.register_blueprint(pulse_bp)
from routes.activity import activity_bp; app.register_blueprint(activity_bp)
app.register_blueprint(admin_reports_bp)
app.register_blueprint(admin_email_bp)
app.register_blueprint(brand_pipeline_bp)
app.register_blueprint(admin_creators_bp)
app.register_blueprint(ugc_program_bp)
app.register_blueprint(ugc_supply_bp)
app.register_blueprint(content_hub_bp)
app.register_blueprint(local_bp)
from routes.onboarding_preview import onboarding_preview_bp; app.register_blueprint(onboarding_preview_bp)
app.register_blueprint(creator_approval_bp)

from media_proxy_routes import media_proxy, persist_social_avatar
app.register_blueprint(media_proxy)

_CORS_ALLOWED_ORIGINS = [
    "http://localhost:3000",
    "http://localhost:3001",
    "https://app.newcollab.co",
    "https://newcollab.co",
    "https://www.newcollab.co",
    "https://api.newcollab.co"
]

def _cors_preflight_response():
    """Return a CORS preflight response for the current request origin."""
    origin = request.headers.get('Origin', '')
    response = make_response()
    response.headers['Access-Control-Allow-Origin'] = origin if origin in _CORS_ALLOWED_ORIGINS else 'https://app.newcollab.co'
    response.headers['Access-Control-Allow-Methods'] = 'GET, POST, PUT, DELETE, PATCH, OPTIONS'
    response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization, X-CSRF-Token, X-Admin-Token'
    response.headers['Access-Control-Allow-Credentials'] = 'true'
    response.headers['Access-Control-Max-Age'] = '600'
    return response, 200

# Catch-all OPTIONS handler — covers every route, including those that don't
# explicitly declare OPTIONS. This is the most reliable approach on Vercel
# serverless where before_request may not intercept Flask's built-in OPTIONS.
@app.route('/<path:path>', methods=['OPTIONS'])
def handle_options_catchall(path):
    return _cors_preflight_response()

@app.route('/', methods=['OPTIONS'])
def handle_options_root():
    return _cors_preflight_response()

# Keep before_request as a secondary safety net
@app.before_request
def handle_options():
    if request.method == 'OPTIONS':
        return _cors_preflight_response()

def log_request():
    app.logger.info(f"🟢 Raw request: Method={request.method}, Path={request.path}, FullPath={request.full_path}, URL={request.url}, BaseURL={request.base_url}, Args={request.args}")


# Legacy marketplace routes that change bookings, payments, campaigns, applications and packages had no login
# check at all. Until each gets an ownership check, at least nobody anonymous can call them.
_LOGIN_REQUIRED_LEGACY = re.compile(
    r"^/(?:campaigns/\d+(?:/status)?|applications/\d+/(?:accept|decline|inquire|update-status)|"
    r"packages/\d+(?:/status)?|confirm-content/\d+|release-payment/\d+)$")


@app.before_request
def _legacy_routes_need_login():
    if request.method in ('OPTIONS', 'GET', 'HEAD') and request.path != '/collaboration-requests':
        return None
    if request.path == '/collaboration-requests' or _LOGIN_REQUIRED_LEGACY.match(request.path or ''):
        if not session.get('user_id'):
            return jsonify({'error': 'Authentication required'}), 401
    return None


# Add CORS headers to all responses
@app.after_request
def add_cors_headers(response):
    origin = request.headers.get('Origin')
    allowed_origins = [
        'http://localhost:3000',
        'http://localhost:3001',
        'https://app.newcollab.co',
        'https://newcollab.co',
        'https://www.newcollab.co',
        'https://api.newcollab.co'
    ]
    if origin in allowed_origins:
        response.headers['Access-Control-Allow-Origin'] = origin
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        response.headers['Access-Control-Expose-Headers'] = 'Content-Type, X-CSRF-Token, Set-Cookie'
    elif str(response.headers.get('Access-Control-Allow-Credentials', '')).lower() == 'true':
        # Older routes copy any Origin into the CORS headers. With credentials that lets any website read a
        # signed-in user's data (profile, address), so only our own sites keep credentialed CORS.
        response.headers.pop('Access-Control-Allow-Origin', None)
        response.headers.pop('Access-Control-Allow-Credentials', None)
    response.headers.setdefault('X-Content-Type-Options', 'nosniff')
    response.headers.setdefault('X-Frame-Options', 'DENY')
    response.headers.setdefault('Referrer-Policy', 'strict-origin-when-cross-origin')
    if is_production:
        response.headers.setdefault('Strict-Transport-Security', 'max-age=31536000; includeSubDomains')
    # CORS preflight must not mint/overwrite the session cookie before POST /google-signup.
    if request.method == 'OPTIONS':
        _abandon_empty_session()
    return response

# PR Categories for wishlist management
VALID_PR_CATEGORIES = [
    'Skincare & Beauty',
    'Fashion & Style',
    'Tech & Gadgets',
    'Wellness & Fitness',
    'Food & Nutrition',
    'Travel & Adventure',
    'Gaming',
    'Sustainable/Eco',
    'Parenting & Family',
    'Home & Lifestyle',
    'Music & Entertainment',
    'Sports & Outdoors',
    'Health & Medical',
    'Finance & Business',
    'Arts & Crafts',
    'Education',
    'Automotive',
    'Pet Products',
    'Books & Literature',
    'Photography'
]

def map_niche_to_pr_categories(niche_value):
    """Map niche value(s) to valid PR categories."""
    if not niche_value:
        return []

    # Parse niche into a list
    niche_list = []
    if isinstance(niche_value, str):
        if niche_value.strip().startswith('[') and niche_value.strip().endswith(']'):
            try:
                parsed = json.loads(niche_value)
                if isinstance(parsed, list):
                    niche_list = [str(item).strip() for item in parsed if item]
                else:
                    niche_list = [str(parsed).strip()] if parsed else []
            except (json.JSONDecodeError, ValueError):
                cleaned = niche_value.strip()[1:-1]
                matches = re.findall(r'["\']([^"\']*)["\']', cleaned)
                if matches:
                    niche_list = [m.strip() for m in matches if m.strip()]
                else:
                    niche_list = [item.strip().strip('"\'') for item in cleaned.split(',') if item.strip()]
        else:
            niche_list = [niche_value.strip()] if niche_value.strip() else []
    elif isinstance(niche_value, list):
        niche_list = [str(item).strip() for item in niche_value if item]
    else:
        niche_list = [str(niche_value).strip()] if niche_value else []

    # Map niche values to valid PR categories
    mapped_categories = []
    for niche_item in niche_list:
        niche_lower = niche_item.lower().strip()

        # Direct match (case-insensitive)
        for valid_category in VALID_PR_CATEGORIES:
            if valid_category.lower() == niche_lower:
                if valid_category not in mapped_categories:
                    mapped_categories.append(valid_category)
                break
        else:
            # Fuzzy matching for common variations
            niche_mappings = {
                'beauty': 'Skincare & Beauty',
                'skincare': 'Skincare & Beauty',
                'fashion': 'Fashion & Style',
                'style': 'Fashion & Style',
                'tech': 'Tech & Gadgets',
                'technology': 'Tech & Gadgets',
                'gadgets': 'Tech & Gadgets',
                'wellness': 'Wellness & Fitness',
                'fitness': 'Wellness & Fitness',
                'health': 'Health & Medical',
                'food': 'Food & Nutrition',
                'nutrition': 'Food & Nutrition',
                'travel': 'Travel & Adventure',
                'adventure': 'Travel & Adventure',
                'gaming': 'Gaming',
                'games': 'Gaming',
                'sustainable': 'Sustainable/Eco',
                'eco': 'Sustainable/Eco',
                'parenting': 'Parenting & Family',
                'family': 'Parenting & Family',
                'home': 'Home & Lifestyle',
                'lifestyle': 'Home & Lifestyle',
                'music': 'Music & Entertainment',
                'entertainment': 'Music & Entertainment',
                'sports': 'Sports & Outdoors',
                'outdoors': 'Sports & Outdoors',
                'medical': 'Health & Medical',
                'finance': 'Finance & Business',
                'business': 'Finance & Business',
                'arts': 'Arts & Crafts',
                'crafts': 'Arts & Crafts',
                'education': 'Education',
                'automotive': 'Automotive',
                'cars': 'Automotive',
                'pet': 'Pet Products',
                'pets': 'Pet Products',
                'books': 'Books & Literature',
                'literature': 'Books & Literature',
                'photography': 'Photography',
                'photo': 'Photography'
            }

            # Check if any part of the niche matches
            for key, mapped_category in niche_mappings.items():
                if key in niche_lower:
                    if mapped_category not in mapped_categories:
                        mapped_categories.append(mapped_category)
                    break

    return mapped_categories

def sync_niche_to_pr_wishlist(creator_id, niche, conn=None):
    """Automatically populate pr_wishlist from niche if pr_wishlist is empty."""
    try:
        if not niche or not creator_id:
            return

        should_close = False
        if conn is None:
            conn = get_db_connection()
            should_close = True

        cursor = conn.cursor(cursor_factory=RealDictCursor)

        # Check if pr_wishlist is empty or null
        cursor.execute("SELECT pr_wishlist FROM creators WHERE id = %s", (creator_id,))
        result = cursor.fetchone()

        if result:
            pr_wishlist = result.get('pr_wishlist')
            is_empty = False

            # Check if pr_wishlist is empty
            if pr_wishlist is None:
                is_empty = True
            elif isinstance(pr_wishlist, str):
                try:
                    parsed = json.loads(pr_wishlist) if pr_wishlist else []
                    is_empty = len(parsed) == 0
                except:
                    is_empty = pr_wishlist.strip() in ['', '[]', 'null']
            elif isinstance(pr_wishlist, list):
                is_empty = len(pr_wishlist) == 0
            else:
                is_empty = True

            # If empty, populate with niche
            if is_empty and niche:
                mapped_categories = map_niche_to_pr_categories(niche)

                if not mapped_categories:
                    return

                pr_wishlist_json = json.dumps(mapped_categories, ensure_ascii=False)

                try:
                    cursor.execute("""
                        UPDATE creators
                        SET pr_wishlist = %s::jsonb
                        WHERE id = %s
                    """, (pr_wishlist_json, creator_id))
                    conn.commit()
                except Exception as e:
                    # Try separate table approach
                    try:
                        cursor.execute("DELETE FROM pr_wishlist WHERE creator_id = %s", (creator_id,))
                        for category in mapped_categories:
                            cursor.execute(
                                "INSERT INTO pr_wishlist (creator_id, category) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                                (creator_id, category)
                            )
                        conn.commit()
                    except Exception as table_error:
                        pass

        cursor.close()
        if should_close:
            conn.close()

    except Exception as e:
        app.logger.error(f"Error syncing niche to pr_wishlist for creator {creator_id}: {str(e)}")
        if should_close and conn:
            conn.close()

# Database connection
def get_db_connection():
    try:
        conn = psycopg2.connect(os.getenv('DATABASE_URL'), cursor_factory=RealDictCursor)
        conn.autocommit = True
        app.logger.info("🟢 Database connection established")
        return conn
    except Exception as e:
        app.logger.error(f"🔥 Database connection error: {str(e)}")
        raise

def release_db_connection(conn):
    try:
        if conn and not conn.closed:
            conn.close()
            app.logger.info("🟢 Database connection closed")
        else:
            app.logger.warning("🔥 Attempted to close invalid or already closed connection")
    except Exception as e:
        app.logger.error(f"🔥 Error closing database connection: {str(e)}")

# Initialize creator approval routes with database connection
init_approval_routes(get_db_connection)


@app.after_request
def _stamp_last_seen(response):
    # users.last_seen_at for activation tracking: any successful signed-in request, at most once an hour.
    if request.method != 'OPTIONS' and response.status_code < 400:
        from services.last_seen import touch_last_seen
        touch_last_seen(session, get_db_connection, app.logger)
    return response

# Global error handler
@app.errorhandler(Exception)
def handle_error(error):
    # Let Flask/Werkzeug HTTP errors (404/403/400/…) keep their real status codes.
    # Without this, abort(404) from media-proxy becomes a logged 500.
    if isinstance(error, HTTPException):
        return error

    app.logger.error(
        "Unhandled error on %s: %s",
        request.path,
        str(error).encode('ascii', 'replace').decode('ascii'),
    )
    response = jsonify({"error": "An unexpected error occurred. Please try again later."})
    origin = request.headers.get('Origin')
    allowed_origins = [
        'http://localhost:3000',
        'http://localhost:3001',
        'https://app.newcollab.co',
        'https://newcollab.co',
        'https://www.newcollab.co',
        'https://api.newcollab.co'
    ]
    if origin in allowed_origins:
        response.headers['Access-Control-Allow-Origin'] = origin
        response.headers['Access-Control-Allow-Credentials'] = 'true'
    return response, 500


@app.route('/')
def home():
    return jsonify({'message': 'Flask backend is running!'})


# Favicon handler
@app.route('/favicon.<ext>')
def favicon(ext):
    return jsonify({"error": "Favicon not found"}), 404


# Stripe Configuration - must use secret key (sk_), not publishable key (pk_)
stripe.api_key = os.getenv('STRIPE_SECRET_KEY')

# TikTok Pixel Configuration for server-side tracking
TIKTOK_ACCESS_TOKEN = os.getenv('TIKTOK_ACCESS_TOKEN')
TIKTOK_PIXEL_ID = os.getenv('TIKTOK_PIXEL_ID', 'D8RDMRBC77U5P88O6G70')
TIKTOK_EVENTS_API_URL = 'https://business-api.tiktok.com/open_api/v1.3/event/track/'

# PayPal Configuration
#paypalrestsdk.configure({
#   "mode": "sandbox",  # Change to "live" for production
#    "client_id": "AdcSPBFMx1tyFYYM0w7OPguxT3BrrL8J2PoZiiSy58--ou77qv37Av2SCT3s2kiyUBN9WsRpjm4PaFvN",
#    "client_secret": "EPrUnQjf8LBTKvYFw-kQn8WoOjDk_FAutJ1WLtsBxATFaXRn7kW69fGQf-IM6ACOrUT_XQoI7U1Gz24E",
#})


# Initialize the scheduler
#def auto_update_subscriptions():
#    conn = get_db_connection()
#    cursor = conn.cursor()

    # Renew active subscriptions monthly
#    cursor.execute('''
#        UPDATE brand_subscriptions
#        SET start_date = start_date + INTERVAL '1 month',
#            end_date = end_date + INTERVAL '1 month',
#            status = CASE 
#                WHEN end_date + INTERVAL '1 month' > NOW() THEN 'active'
#                ELSE 'inactive'
#            END
#        WHERE status = 'active' AND end_date <= CURRENT_DATE
#    ''')

    # Reset deliverable statuses for renewed subscriptions
#    cursor.execute('''
#        INSERT INTO subscription_deliverables (subscription_id, creator_id, type, platform, quantity, status, created_at, updated_at)
#       SELECT bs.id, csp.creator_id, (d->>'type')::VARCHAR, (d->>'platform')::VARCHAR, (d->>'quantity')::INTEGER, 'Pending', NOW(), NOW()
#        FROM brand_subscriptions bs
#        JOIN creator_subscription_packages csp ON bs.package_id = csp.id
#        CROSS JOIN jsonb_array_elements(csp.deliverables) d
#        WHERE bs.status = 'active' AND bs.end_date <= CURRENT_DATE
#        ON CONFLICT DO NOTHING
#    ''')

#    conn.commit()
#    conn.close()


# Supabase credentials
SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")
SUPABASE_BUCKET = os.getenv("SUPABASE_BUCKET", "creators")

# Database credentials
DB_HOST = os.getenv("DB_HOST")
DB_USER = os.getenv("DB_USER")
DB_NAME = os.getenv("DB_NAME")
DB_PASSWORD = os.getenv("DB_PASSWORD")
DB_PORT = os.getenv("DB_PORT", "5432")

# Initialize Supabase client
supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)

# Allowed file extensions (updated to include video types)
ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'pdf', 'txt', 'mp4', 'mov', 'webm', 'avi'}

# Utility function to validate file extensions
def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS


def normalize_social_handle(handle, platform=None):
    """
    Normalize a social media handle by:
    - Extracting handle from full URLs
    - Removing @ symbols
    - Removing emojis and special characters
    - Stripping whitespace

    Args:
        handle: The raw input (could be URL, @username, or just username)
        platform: Optional platform name for URL parsing (instagram, tiktok, youtube, etc.)

    Returns:
        Cleaned handle string (just the username part)
    """
    if not handle:
        return handle

    handle = str(handle).strip()

    # URL patterns for common social platforms
    url_patterns = [
        # Instagram
        r'(?:https?://)?(?:www\.)?instagram\.com/([a-zA-Z0-9_.]+)/?.*',
        # TikTok
        r'(?:https?://)?(?:www\.)?tiktok\.com/@?([a-zA-Z0-9_.]+)/?.*',
        # YouTube channel/user
        r'(?:https?://)?(?:www\.)?youtube\.com/(?:@|channel/|user/|c/)?([a-zA-Z0-9_-]+)/?.*',
        # Twitter/X
        r'(?:https?://)?(?:www\.)?(?:twitter|x)\.com/([a-zA-Z0-9_]+)/?.*',
        # Pinterest
        r'(?:https?://)?(?:www\.)?pinterest\.com/([a-zA-Z0-9_]+)/?.*',
    ]

    # Try to extract handle from URL
    for pattern in url_patterns:
        match = re.match(pattern, handle, re.IGNORECASE)
        if match:
            handle = match.group(1)
            break

    # Remove leading @ symbols (handle multiple @@)
    handle = handle.lstrip('@')

    # Remove emojis and most special characters, keep alphanumeric, underscore, period, hyphen
    # This regex removes emojis and special unicode characters
    handle = re.sub(r'[^\w.\-]', '', handle, flags=re.UNICODE)

    # Remove any remaining non-ASCII characters (emojis that slipped through)
    handle = handle.encode('ascii', 'ignore').decode('ascii')

    # Collapse consecutive periods only (Instagram forbids ..). Keep consecutive
    # underscores — real handles like jerricalee__ are valid.
    handle = re.sub(r'\.{2,}', '.', handle)

    # Strip leading/trailing periods and hyphens only (NOT underscores - they're valid in handles)
    # e.g. tatjanapolanco_ is a valid Instagram handle with trailing underscore
    handle = handle.strip('.-')

    return handle


def is_production_environment():
    """Helper function to determine if we're in production environment"""
    flask_env = os.getenv('FLASK_ENV')
    node_env = os.getenv('NODE_ENV')
    vercel_env = os.getenv('VERCEL_ENV')
    vercel_url = os.getenv('VERCEL_URL', '')

    is_prod = (
        flask_env == 'production' or
        node_env == 'production' or
        vercel_env == 'production' or
        'vercel' in vercel_url.lower()
    )

    # Log environment variables for debugging
    app.logger.info(f"🔍 Environment check - FLASK_ENV: {flask_env}, NODE_ENV: {node_env}, VERCEL_ENV: {vercel_env}, VERCEL_URL: {vercel_url}, is_production: {is_prod}")

    return is_prod


def get_base_url():
    """Helper function to get the appropriate base URL for the environment"""
    return 'https://newcollab.co' if is_production_environment() else 'http://localhost:3000'


def scrape_profile_image_url(social_links):
    """
    Extract profile image URL from creator's social profiles using in-house scraper.
    Returns the first successful profile image URL, or None if scraping fails.

    Priority: TikTok > Instagram (TikTok avatars are more stable/persistent)
    """
    if not social_links:
        return None

    # Sort to prioritize TikTok, then Instagram
    platform_priority = {'TikTok': 1, 'Instagram': 2}
    sorted_links = sorted(
        social_links,
        key=lambda x: platform_priority.get(x.get('platform'), 99)
    )

    for link in sorted_links:
        platform = (link.get('platform') or '').lower()
        url = link.get('url', '')

        # Extract handle from URL
        handle = url.rstrip('/').split('/')[-1].lstrip('@')
        if not handle or len(handle) < 2:
            continue

        try:
            if platform == 'tiktok' and scrape_tiktok:
                app.logger.info(f"📸 Scraping TikTok profile image for @{handle}")
                profile = scrape_tiktok(handle, results_limit=1)
                avatar_url = profile.get('avatarUrl', '')
                if avatar_url:
                    hosted = persist_social_avatar(avatar_url, dest_prefix=f"avatars/{handle}")
                    app.logger.info(f"✅ Got TikTok avatar URL for @{handle}")
                    return hosted or avatar_url

            elif platform == 'instagram' and scrape_instagram:
                app.logger.info(f"📸 Scraping Instagram profile image for @{handle}")
                profile = scrape_instagram(handle, results_limit=1)
                # Instagram scrape returns profile_pic_url in the raw shape
                # but the processed shape might have it elsewhere
                avatar_url = profile.get('profile_pic_url', '') or profile.get('avatarUrl', '')
                if avatar_url:
                    hosted = persist_social_avatar(avatar_url, dest_prefix=f"avatars/{handle}")
                    app.logger.info(f"✅ Got Instagram avatar URL for @{handle}")
                    return hosted or avatar_url

        except InHouseScrapeError as e:
            app.logger.warning(f"⚠️ Scrape failed for {platform} @{handle}: {e}")
            continue
        except Exception as e:
            app.logger.warning(f"⚠️ Unexpected error scraping {platform} @{handle}: {e}")
            continue

    app.logger.warning("⚠️ Could not scrape profile image from any social platform")
    return None


def upload_file_to_supabase(file, bucket_name):
    """
    Uploads a file to Supabase and returns its public URL.
    """
    try:
        if file and allowed_file(file.filename):
            # Generate a secure filename
            unique_prefix = uuid.uuid4().hex
            filename = f"{unique_prefix}_{secure_filename(file.filename)}"
            print(f"Uploading file: {filename}, Bucket: {bucket_name}, Content-Type: {file.content_type}")

            # Read file content
            file_data = file.read()

            # Upload file to Supabase
            upload_response = supabase.storage.from_(bucket_name).upload(filename, file_data, {
                "content-type": file.content_type
            })

            # Print and inspect upload_response for debugging
            print(f"Upload response type: {type(upload_response)}")
            print(f"Upload response content: {upload_response}")

            # If the response is not iterable, adapt based on the structure
            if hasattr(upload_response, 'error') and upload_response.error:
                raise Exception(f"Supabase Upload Error: {upload_response.error}")

            # Fetch public URL
            public_url_response = supabase.storage.from_(bucket_name).get_public_url(filename)
            print(f"Uploaded file URL: {public_url_response}")
            return public_url_response

        raise ValueError("Invalid file or unsupported file type.")

    except Exception as e:
        print(f"Error uploading file to Supabase: {e}")
        raise

def normalize_instagram_url(url):
    try:
        parsed_url = urlparse(url)
        # Check if the URL is from Instagram and contains a reel
        if 'instagram.com' in parsed_url.netloc and '/reel/' in parsed_url.path:
            # Extract the part after '/reel/'
            parts = parsed_url.path.split('/reel/')
            if len(parts) > 1:
                reel_id = parts[1].split('/')[0]  # Get the first part after '/reel/'
                # Construct the normalized URL
                normalized_url = urlunparse((
                    parsed_url.scheme,  # 'https'
                    parsed_url.netloc,  # 'www.instagram.com'
                    f'/reel/{reel_id}/',  # Path: '/reel/{REEL_ID}/'
                    '', '', '',  # Clear query, params, and fragments
                ))
                return normalized_url
        return None  # Return None if the URL is invalid
    except Exception as e:
        print(f"Error normalizing URL: {e}")
        return None


def _placeholder_username(cursor, email):
    """Free username for a creator row created before onboarding step 1."""
    base = re.sub(r'[^a-z0-9._]', '', (email or '').split('@')[0].lower())[:40] or 'creator'
    candidate = base
    for _ in range(10):
        cursor.execute('SELECT 1 FROM creators WHERE LOWER(username) = LOWER(%s)', (candidate,))
        if not cursor.fetchone():
            return candidate
        candidate = f"{base}_{uuid.uuid4().hex[:6]}"
    return f"creator_{uuid.uuid4().hex[:12]}"


def _record_promo_signup(conn, user_id, code):
    """Promote Newcollab: credit the creator whose referral link (?promo=) brought this signup."""
    if not code:
        return
    try:
        from services.ugc_program import record_signup
        record_signup(conn, user_id, code)
    except Exception as err:
        conn.rollback()
        print(f"[promote] referral skipped: {err}")


def _record_signup_offer(conn, user_id, ref):
    """Link offers (?ref=polly_trial7 from the creator cold email): checkout honours them later."""
    if not ref:
        return
    try:
        from services.creator_offers import record_offer
        record_offer(conn, user_id, ref)
    except Exception as err:
        conn.rollback()
        print(f"[offer] skipped: {err}")


def _create_pending_creator(cursor, user_id, email):
    cursor.execute(
        '''
        INSERT INTO creators (user_id, username, approval_status)
        VALUES (%s, %s, 'pending')
        RETURNING id
        ''',
        (user_id, _placeholder_username(cursor, email)),
    )
    return cursor.fetchone()['id']


# Google Sign-In endpoint (existing users only)
@app.route('/google-signup', methods=['POST', 'OPTIONS'])
def google_signup():
    if request.method == 'OPTIONS':
        response = make_response()
        origin = request.headers.get('Origin', '')
        allowed = ['https://app.newcollab.co', 'https://newcollab.co', 'http://localhost:3000']
        if origin in allowed:
            response.headers['Access-Control-Allow-Origin'] = origin
        else:
            response.headers['Access-Control-Allow-Origin'] = 'https://app.newcollab.co'
        response.headers['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization, X-CSRF-Token'
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        return response, 200

    try:
        # Region check FIRST - block restricted regions before any processing
        if is_request_from_restricted_region():
            app.logger.warning("🚫 Google signup blocked - restricted region")
            return jsonify({'error': 'Service not available in your region'}), 403

        data = request.get_json()
        if not data or 'idToken' not in data:
            app.logger.error("Missing idToken in request")
            return jsonify({'error': 'Missing ID token'}), 400

        id_token_str = data.get('idToken')
        email = data.get('email')
        name = data.get('name')
        try:
            signup_country = creator_country.validate(data.get('country'), data.get('country_other'))
        except CountryError as country_err:
            return jsonify({'error': str(country_err)}), 400

        app.logger.debug(f"Received Google Sign-In request: email={email}, name={name}, idToken={id_token_str[:50]}...")

        # Verify Firebase ID token
        client_id = "auth-app-feed3"  # Firebase project ID
        app.logger.debug(f"Using client_id (project ID): {client_id}")
        try:
            idinfo = id_token.verify_firebase_token(id_token_str, Request(), client_id)
            app.logger.debug(f"Verified token: issuer={idinfo['iss']}, audience={idinfo['aud']}, email={idinfo['email']}, kid={idinfo.get('kid')}")
        except ValueError as e:
            app.logger.error(f"Token verification failed: {str(e)}")
            try:
                decoded = jwt.decode(id_token_str, options={"verify_signature": False})
                app.logger.debug(f"Token payload (unverified): audience={decoded.get('aud')}, issuer={decoded.get('iss')}, email={decoded.get('email')}, kid={decoded.get('kid')}, iat={decoded.get('iat')}, exp={decoded.get('exp')}")
            except Exception as decode_error:
                app.logger.error(f"Failed to decode token payload: {str(decode_error)}")
            return jsonify({'error': f'Invalid token: {str(e)}'}), 401

        if idinfo['iss'] != f"https://securetoken.google.com/{client_id}":
            app.logger.error(f"Invalid token issuer: {idinfo['iss']}, expected: https://securetoken.google.com/{client_id}")
            return jsonify({'error': 'Invalid token issuer'}), 401

        if (idinfo.get('email') or '').strip().lower() != (email or '').strip().lower():
            app.logger.error(f"Email mismatch: token_email={idinfo['email']}, provided_email={email}")
            return jsonify({'error': 'Email mismatch'}), 401
        if idinfo.get('email_verified') is not True:
            # An unverified Firebase email account could otherwise sign in as whoever owns that address.
            return jsonify({'error': 'Please verify your email with Google first'}), 401

        # Connect to database
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        # Check if user exists
        cursor.execute(
            'SELECT id, email, role FROM users WHERE LOWER(email) = LOWER(%s)',
            (email,),
        )
        user = cursor.fetchone()

        if user:
            # Existing user: Fetch creator_id and onboarding status if role is creator
            user_id = user['id']
            role = user['role']
            creator_id = None
            onboarding_complete = True
            approval_status = None

            if role == 'creator':
                cursor.execute('SELECT id, username, niche, approval_status FROM creators WHERE user_id = %s', (user_id,))
                creator = cursor.fetchone()
                if creator:
                    creator_id = creator['id']
                    # Check onboarding status (same logic as regular login)
                    onboarding_complete = bool(
                        creator.get('username') and
                        creator.get('niche')
                    )
                    approval_status = creator.get('approval_status')
                else:
                    # Email signup that never reached onboarding step 1.
                    creator_id = _create_pending_creator(cursor, user_id, email)
                    onboarding_complete = False
                    approval_status = 'pending'
                    cursor.execute("UPDATE users SET is_verified = TRUE WHERE id = %s", (user_id,))
                    app.logger.info(f"Created missing creator {creator_id} for Google login user {user_id}")

            # Update last_login timestamp for Google OAuth login
            cursor.execute("UPDATE users SET last_login = NOW() WHERE id = %s", (user_id,))
            conn.commit()

            brand_id = None
            if role == 'brand':
                cursor.execute("SELECT id FROM brands WHERE user_id = %s ORDER BY id LIMIT 1", (user_id,))
                brand_row = cursor.fetchone()
                brand_id = brand_row['id'] if brand_row else None
            _establish_auth_session(user_id, role, creator_id=creator_id, brand_id=brand_id)

            # Determine redirect URL based on role and onboarding status
            if role == 'creator':
                if not onboarding_complete and approval_status not in ('approved', 'pro_approved', 'rejected'):
                    redirect_url = '/onboarding'
                elif approval_status in ('pending', 'rejected'):
                    redirect_url = '/creator/waitlist'
                else:
                    redirect_url = '/creator/dashboard/matches'
            else:
                redirect_url = '/brand/workspace'

            app.logger.info(f"Logged in existing user: {user_id}, role: {role}, creator_id: {creator_id}, onboarding: {onboarding_complete}")
            app.logger.debug(f"Session before response: {sorted(session.keys())}")
            conn.close()

            return _auth_json_response({
                'user_id': user_id,
                'user_role': role,
                'creator_id': creator_id,
                'approval_status': approval_status,
                'onboarding_complete': onboarding_complete,
                'needs_onboarding': not onboarding_complete,
                'redirect_url': redirect_url
            }, 200)
        else:
            # New user: Create account via Google signup
            app.logger.info(f"Creating new account for Google user: {email}")

            # Parse name from Google (may be "First Last" or just "First")
            name_parts = (name or '').strip().split(' ', 1)
            first_name = name_parts[0] if name_parts else ''
            last_name = name_parts[1] if len(name_parts) > 1 else ''

            # Generate unusable password for Google-only accounts (DB requires non-null)
            import uuid
            google_placeholder_password = f"{GOOGLE_PASSWORD_PREFIX}{uuid.uuid4().hex}"

            # Create user (already verified via Google)
            cursor.execute(
                '''
                INSERT INTO users (first_name, last_name, email, password, role, is_verified, verification_token, last_login)
                VALUES (%s, %s, %s, %s, 'creator', TRUE, NULL, NOW())
                RETURNING id
                ''',
                (first_name or None, last_name or None, email, google_placeholder_password)
            )
            user_id = cursor.fetchone()['id']
            app.logger.info(f"Created new user with ID: {user_id}")

            # Minimal creator profile; onboarding step 1 sets the real handle.
            creator_id = _create_pending_creator(cursor, user_id, email)
            app.logger.info(f"Created new creator with ID: {creator_id}")
            if signup_country[0]:
                creator_country.save_country(cursor, user_id, *signup_country)

            conn.commit()
            _record_promo_signup(conn, user_id, data.get('promo_code'))
            _record_signup_offer(conn, user_id, data.get('signup_ref'))

            _establish_auth_session(user_id, 'creator', creator_id=creator_id)

            conn.close()

            return _auth_json_response({
                'user_id': user_id,
                'user_role': 'creator',
                'creator_id': creator_id,
                'approval_status': 'pending',
                'onboarding_complete': False,
                'needs_onboarding': True,
                'redirect_url': '/onboarding'
            }, 201)

    except ValueError as e:
        app.logger.error(f"Token verification failed: {str(e)}")
        return jsonify({'error': 'Invalid token: ' + str(e)}), 401
    except psycopg2.Error as e:
        app.logger.error(f"Database error: {str(e)}")
        return jsonify({'error': 'Database error. Please try again.'}), 500
    except Exception as e:
        app.logger.error(f"Unexpected error in google_signup: {str(e)}")
        return jsonify({'error': 'An unexpected error occurred. Please try again.'}), 500
    
@app.route('/forgot-password', methods=['POST'])
def forgot_password():
    try:
        data = request.get_json()
        if not data or 'email' not in data:
            app.logger.error("Missing email in forgot password request")
            return jsonify({'error': 'Email is required'}), 400

        email = (data['email'] or '').strip()

        # Connect to database
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        # Check if user exists and has a password
        cursor.execute(
            'SELECT id, email, password FROM users WHERE LOWER(email) = LOWER(%s)',
            (email,),
        )
        user = cursor.fetchone()
        conn.close()

        if not user:
            app.logger.info(f"No account found for email: {email}")
            return jsonify({'error': 'Email not found'}), 404

        if user['password'] is None:
            app.logger.info(f"User {email} uses Google Sign-In; cannot reset password")
            return jsonify({'error': 'This account uses Google Sign-In. Please sign in with Google.'}), 400

        # Dedicated reset JWT. Flask-JWT-Extended access tokens put a dict in `sub`,
        # and PyJWT 2.10 rejects that on decode ("Subject must be a string").
        try:
            secret_key = os.getenv('JWT_SECRET_KEY')
            token = pyjwt.encode({
                'sub': str(user['id']),
                'email': user['email'],  # as stored, not as typed (case differs: "Name@gmail.com")
                'purpose': 'password_reset',
                'iat': int(time.time()),
                'exp': int(time.time()) + 3600,
            }, secret_key, algorithm='HS256')
            if isinstance(token, bytes):
                token = token.decode('utf-8')
        except Exception as e:
            app.logger.error(f"JWT token creation error: {str(e)}")
            return jsonify({'error': 'Failed to generate reset token.'}), 500

        # Send reset email
        smtp_server = os.getenv('SMTP_SERVER', 'smtp.gmail.com')
        smtp_port = int(os.getenv('SMTP_PORT', 587))
        smtp_username = os.getenv('SMTP_USERNAME')
        smtp_password = os.getenv('SMTP_PASSWORD')
        frontend_url = os.getenv('FRONTEND_URL', 'https://app.newcollab.co').rstrip('/')
        reset_url = f"{frontend_url}/reset-password?token={quote(token, safe='-_.')}"

        msg = MIMEMultipart('alternative')
        msg['From'] = smtp_username
        msg['To'] = email
        msg['Subject'] = "Password Reset Request"
        text_body = f"""Hello,

You requested to reset your password. Open this link to set a new password:
{reset_url}

This link expires in 1 hour. If you did not request a password reset, ignore this email.

Newcollab
"""
        html_body = f"""<p>Hello,</p>
<p>You requested to reset your password. Click the button below to set a new password:</p>
<p><a href="{reset_url}" style="display:inline-block;padding:12px 20px;background:#26A69A;color:#fff;text-decoration:none;border-radius:8px;font-weight:600;">Reset password</a></p>
<p>Or copy this link:<br>{reset_url}</p>
<p>This link expires in 1 hour. If you did not request a password reset, ignore this email.</p>
<p>Newcollab</p>"""
        msg.attach(MIMEText(text_body, 'plain'))
        msg.attach(MIMEText(html_body, 'html'))

        try:
            server = smtplib.SMTP(smtp_server, smtp_port)
            server.starttls()
            server.login(smtp_username, smtp_password)
            server.sendmail(smtp_username, email, msg.as_string())
            server.quit()
            app.logger.info(f"Password reset email sent to: {email}")
        except Exception as e:
            app.logger.error(f"Failed to send reset email to {email}: {str(e)}")
            return jsonify({'error': 'Failed to send reset email. Please try again.'}), 500

        return jsonify({'message': 'Password reset email sent. Please check your inbox.'}), 200

    except psycopg2.Error as e:
        app.logger.error(f"Database error: {str(e)}")
        return jsonify({'error': 'Database error. Please try again.'}), 500
    except Exception as e:
        app.logger.error(f"Unexpected error in forgot_password: {str(e)}")
        return jsonify({'error': 'An unexpected error occurred. Please try again.'}), 500

# Reset Password endpoint
@app.route('/reset-password', methods=['GET', 'POST'])
def reset_password():
    frontend_url = os.getenv('FRONTEND_URL', 'https://app.newcollab.co').rstrip('/')
    if request.method == 'GET':
        token = request.args.get('token') or ''
        dest = f"{frontend_url}/reset-password"
        if token:
            dest = f"{dest}?token={quote(token, safe='-_.')}"
        return redirect(dest, code=302)

    try:
        data = request.get_json()
        if not data or not all(key in data for key in ['token', 'new_password']):
            app.logger.error("Missing token or new_password in reset password request")
            return jsonify({'error': 'Token and new password are required'}), 400

        token = str(data['token'] or '').replace('\n', '').replace('\r', '').replace(' ', '')
        new_password = data['new_password']
        if not token:
            return jsonify({'error': 'Invalid or missing reset token. Request a new link.'}), 400

        try:
            payload = pyjwt.decode(token, os.getenv('JWT_SECRET_KEY'), algorithms=['HS256'])
            if payload.get('purpose') != 'password_reset':
                app.logger.error("Password reset token has wrong purpose")
                return jsonify({'error': 'Invalid password reset link. Request a new one from Forgot Password.'}), 400
            user_id = int(payload['sub'])
            email = payload.get('email')
            if not email:
                app.logger.error("Password reset token missing email")
                return jsonify({'error': 'Invalid password reset link.'}), 400
        except pyjwt.ExpiredSignatureError:
            app.logger.error("Password reset token expired")
            return jsonify({'error': 'Password reset link has expired. Please request a new one.'}), 400
        except pyjwt.InvalidTokenError as e:
            app.logger.error(f"Invalid password reset token: {type(e).__name__}: {e}")
            return jsonify({'error': 'Invalid password reset link. Request a new one from Forgot Password.'}), 400
        except (TypeError, ValueError, KeyError) as e:
            app.logger.error(f"Password reset token payload error: {type(e).__name__}: {e}")
            return jsonify({'error': 'Invalid password reset link.'}), 400

        # Connect to database
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        # Verify user
        # Email case can differ between the link and the account (older links carried the typed email).
        cursor.execute('SELECT id, email FROM users WHERE id = %s AND LOWER(email) = LOWER(%s)', (user_id, email))
        user = cursor.fetchone()

        if not user:
            app.logger.error(f"No user found for password reset: user_id={user_id}")
            conn.close()
            return jsonify({'error': 'Invalid user.'}), 404

        # Hash new password
        hashed_password = bcrypt.hashpw(new_password.encode('utf-8'), bcrypt.gensalt()).decode('utf-8')

        # Update password
        cursor.execute(
            'UPDATE users SET password = %s WHERE id = %s',
            (hashed_password, user_id)
        )
        conn.commit()
        conn.close()

        app.logger.info(f"Password reset successful for user_id: {user_id}, email: {email}")
        return jsonify({'message': 'Password reset successful. Please sign in.'}), 200

    except psycopg2.Error as e:
        app.logger.error(f"Database error: {str(e)}")
        return jsonify({'error': 'Database error. Please try again.'}), 500
    except Exception as e:
        app.logger.error(f"Unexpected error in reset_password: {str(e)}")
        return jsonify({'error': 'An unexpected error occurred. Please try again.'}), 500

# Initialize Pusher
pusher_client = pusher.Pusher(
    app_id=os.getenv('PUSHER_APP_ID'),
    key=os.getenv('PUSHER_KEY'),
    secret=os.getenv('PUSHER_SECRET'),
    cluster=os.getenv('PUSHER_CLUSTER', 'us2'),
    ssl=True
)

def create_notification(user_id, user_role, event_type, data=None, should_send_email=True, parent_conn=None):
    conn = parent_conn
    cursor = None
    try:
        template = NOTIFICATION_TEMPLATES.get(event_type, {}).get(user_role, {})
        if not template:
            app.logger.error(f"No template found for event_type={event_type}, user_role={user_role}")
            return

        message = template['message'](data) if 'message' in template else "Notification triggered."
        action_url = template.get('action_url', lambda d: None)(data) if 'action_url' in template else None
        action_text = template.get('action_text', lambda d: None)(data) if 'action_text' in template else None

        app.logger.debug(f"Creating notification: user_id={user_id}, user_role={user_role}, event_type={event_type}, message={message}, data={data}")
        if not conn:
            conn = get_db_connection()
            if not conn:
                app.logger.error("Failed to establish database connection for notification")
                return
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        # Check for recent similar notification to avoid duplicates
        cursor.execute(
            '''
            SELECT id
            FROM notifications
            WHERE user_id = %s AND user_role = %s AND event_type = %s
            AND created_at > NOW() - INTERVAL '5 minutes'
            LIMIT 1
            ''',
            (user_id, user_role, event_type)
        )
        recent_notification = cursor.fetchone()
        if recent_notification:
            app.logger.info(f"Skipping duplicate notification for user_id={user_id}, event_type={event_type}, recent_notification_id={recent_notification['id']}")
            return

        cursor.execute('SELECT email, role FROM users WHERE id = %s', (user_id,))
        user = cursor.fetchone()
        if not user:
            app.logger.error(f"No user found for user_id: {user_id}")
            return
        if user['role'] != user_role:
            app.logger.error(f"Role mismatch for user_id {user_id}: expected {user_role}, found {user['role']}")
            return

        app.logger.debug(f"User found: email={user['email']}, role={user['role']}")
        # Convert Decimal values to float for JSON serialization
        if data:
            serialized_data = {
                key: float(value) if isinstance(value, decimal.Decimal) else value
                for key, value in data.items()
            }
        else:
            serialized_data = None

        cursor.execute(
            '''
            INSERT INTO notifications (user_id, user_role, event_type, message, data, created_at)
            VALUES (%s, %s, %s, %s, %s, NOW())
            RETURNING id, user_id, user_role, event_type, message, is_read, created_at, data
            ''',
            (user_id, user_role, event_type, message, json.dumps(serialized_data) if serialized_data else None)
        )
        notification = cursor.fetchone()
        notification_id = notification['id']
        app.logger.info(f"Notification inserted: ID {notification_id}, user_id={user_id}, event_type={event_type}")

        # Commit only if using a new connection
        if not parent_conn:
            conn.commit()

        # Serialize notification for Pusher
        serialized_notification = {
            'id': notification['id'],
            'user_id': notification['user_id'],
            'user_role': notification['user_role'],
            'event_type': notification['event_type'],
            'message': notification['message'],
            'is_read': notification['is_read'],
            'created_at': notification['created_at'].isoformat(),
            'data': serialized_data
        }

        # Emit Pusher event
        try:
            channel_name = f'private-user-{user_id}-{user_role}'
            pusher_client.trigger(channel_name, 'new_notification', serialized_notification)
            app.logger.debug(f"Pusher event emitted: channel={channel_name}, event=new_notification")
        except Exception as e:
            app.logger.error(f"Failed to emit Pusher event: {str(e)}")

        if should_send_email:
            for attempt in range(3):
                try:
                    send_email(
                        to_email=user['email'],
                        message=message,
                        data=serialized_data,
                        action_url=action_url,
                        action_text=action_text,
                        user_id=user_id
                    )
                    app.logger.info(f"Email sent to {user['email']} for notification {notification_id}")
                    break
                except Exception as e:
                    app.logger.error(f"Email attempt {attempt + 1} failed for notification {notification_id}: {str(e)}")
                    if attempt == 2:
                        app.logger.error(f"Failed to send email for notification {notification_id} after 3 attempts")

    except Exception as e:
        app.logger.error(f"Error creating notification for user_id {user_id}, event_type {event_type}: {str(e)}")
        if conn and not parent_conn:
            try:
                conn.rollback()
            except Exception as rollback_e:
                app.logger.error(f"Rollback failed: {str(rollback_e)}")
    finally:
        if cursor:
            try:
                cursor.close()
            except Exception as e:
                app.logger.error(f"Error closing cursor: {str(e)}")
        if conn and not parent_conn and not conn.closed:
            try:
                conn.close()
            except Exception as e:
                app.logger.error(f"Error closing connection: {str(e)}")

@app.route('/pusher/auth', methods=['POST'])
def pusher_auth():
    channel_name = request.form.get('channel_name')
    socket_id = request.form.get('socket_id')
    user_id = session.get('user_id')
    if not user_id:
        return jsonify({'error': 'Authentication required'}), 401
    # Private channels are private-user-<id>-<role> / private-notifications-<id>-<role>: only your own id.
    m = re.match(r'^private-(?:user|notifications)-(\d+)-[a-z_]+$', channel_name or '')
    if not m or int(m.group(1)) != int(user_id):
        return jsonify({'error': 'Forbidden'}), 403
    if not channel_name or not socket_id:
        app.logger.error(f"Missing auth parameters: channel_name={channel_name}, socket_id={socket_id}, user_id={user_id}")
        return jsonify({'error': 'Missing authentication parameters'}), 400
    try:
        auth = pusher_client.authenticate(channel=channel_name, socket_id=socket_id, custom_data={'user_id': user_id})
        app.logger.info(f"Authenticated Pusher channel for user_id={user_id}, channel={channel_name}")
        return jsonify(auth)
    except Exception as e:
        app.logger.error(f"Pusher auth error: {str(e)}")
        return jsonify({'error': 'Authentication failed'}), 500

    
    
@app.route('/login', methods=['POST', 'OPTIONS'])
def login():
    if request.method == 'OPTIONS':
        response = jsonify({'success': True})
        response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', 'https://www.newcollab.co')
        response.headers['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        return response, 200

    data = request.get_json()
    email = (data.get('email') or '').strip()
    password = data.get('password')
    app.logger.info("🟢 Login Attempt: email=REDACTED")  # Redact email

    if not email or not password:
        app.logger.error("🔥 Missing email or password")
        response = jsonify({'error': 'Missing email or password'})
        response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', 'https://www.newcollab.co')
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        return response, 400

    conn = get_db_connection()
    if not conn:
        app.logger.error("🔥 Database connection failed")
        response = jsonify({'error': 'Database connection failed'})
        response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', 'https://www.newcollab.co')
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        return response, 500

    cursor = conn.cursor(cursor_factory=RealDictCursor)
    try:
        # A few old accounts share an email in different case (e.g. @Gmail.com and @gmail.com). Take the one
        # whose password matches, most recently used first, instead of whichever row comes back first.
        cursor.execute(
            "SELECT id, password, role, country FROM users WHERE LOWER(email) = LOWER(%s) "
            "ORDER BY last_login DESC NULLS LAST, id DESC",
            (email,),
        )
        candidates = cursor.fetchall() or []
        app.logger.info(f"🟢 User Query Result: {[c.get('id') for c in candidates]}")

        user, password_ok = (candidates[0] if candidates else None), False
        for candidate in candidates:
            if not candidate.get('password') or is_google_only_password(candidate.get('password')):
                continue
            try:
                stored = candidate['password']
                if isinstance(stored, str):
                    stored = stored.encode('utf-8')
                if bcrypt.checkpw(password.encode('utf-8'), stored):
                    user, password_ok = candidate, True
                    break
            except (ValueError, TypeError) as e:
                # Corrupt/legacy non-bcrypt hash — treat as bad credentials, not 500
                app.logger.warning(
                    f"Login rejected: invalid password hash for user_id={candidate.get('id')}: {e}"
                )

        if not user or not password_ok:
            if candidates and all(is_google_only_password(c.get('password')) for c in candidates):
                # Signed up with Google, so there is no password to match. Point them at the Google button instead of
                # a dead-end error. Sign-up already reveals whether an email is taken, so this leaks nothing new.
                app.logger.info(f"Login: Google-only account tried a password user_id={user.get('id')}")
                response = jsonify({'error': GOOGLE_ACCOUNT_LOGIN_ERROR, 'code': 'google_account'})
                response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', 'https://www.newcollab.co')
                response.headers['Access-Control-Allow-Credentials'] = 'true'
                return response, 401
            app.logger.error("🔥 Invalid email or password")
            response = jsonify({'error': 'Invalid email or password'})
            response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', 'https://www.newcollab.co')
            response.headers['Access-Control-Allow-Credentials'] = 'true'
            return response, 401

        user_id = user['id']
        user_role = user['role']
        app.logger.info(f"🟢 User Found: ID={user_id}, Role={user_role}")

        # Same geo gate as signup, after credentials so failed logins stay fast.
        # Known allowed-country accounts skip the IP lookup so their login UX
        # is unchanged. Geo miss still fail-opens (localhost / lookup timeout).
        if should_block_auth_for_region(user.get('country'), timeout=1.0):
            app.logger.warning(f"🚫 Login blocked - restricted region user_id={user_id}")
            response = jsonify({'error': 'Service not available in your region'})
            response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', 'https://www.newcollab.co')
            response.headers['Access-Control-Allow-Credentials'] = 'true'
            return response, 403

        # Update last_login timestamp
        cursor.execute("UPDATE users SET last_login = NOW() WHERE id = %s", (user_id,))
        conn.commit()

        cursor.execute("SELECT id, username, niche, approval_status FROM creators WHERE user_id = %s", (user_id,))
        creator = cursor.fetchone()
        creator_id = creator['id'] if creator else None
        approval_status = creator.get('approval_status') if creator else None
        app.logger.info(f"🟢 Retrieved Creator ID: {creator_id}, approval_status: {approval_status}")
        cursor.execute("SELECT id FROM brands WHERE user_id = %s", (user_id,))
        brand = cursor.fetchone()
        brand_id = brand['id'] if brand else None

        # Check onboarding status for creators
        onboarding_complete = True
        if user_role == 'creator':
            # Onboarding is complete if creator exists with username and niche
            onboarding_complete = bool(
                creator and
                creator.get('username') and
                creator.get('niche')
            )

        _establish_auth_session(user_id, user_role, creator_id=creator_id, brand_id=brand_id)
        app.logger.info(f"🟢 Session Set: user_id={user_id}, role={user_role}, onboarding_complete={onboarding_complete}")

        # Determine redirect URL based on role and onboarding status
        if user_role == 'creator':
            if not onboarding_complete and approval_status not in ('approved', 'pro_approved', 'rejected'):
                redirect_url = '/onboarding'
            elif approval_status in ('pending', 'rejected'):
                redirect_url = '/creator/waitlist'
            else:
                redirect_url = '/creator/dashboard/matches'
        else:
            redirect_url = '/brand/workspace'

        login_response = {
            'message': 'Login successful',
            'user_id': user_id,
            'user_role': user_role,
            'creator_id': creator_id,
            'brand_id': brand_id,
            'approval_status': approval_status,
            'onboarding_complete': onboarding_complete,
            'redirect_url': redirect_url,
            'email_verified': not _email_code_pending(user_id),
        }
        if not login_response['email_verified']:
            login_response['redirect_url'] = '/verify-code'
        # Do not expire the cookie without Domain=.newcollab.co — that creates a
        # host-only empty cookie on api.newcollab.co that shadows the real SID.
        response = _auth_json_response(login_response, 200)
        response.set_cookie('session_app', '', samesite='None', secure=True, httponly=True, max_age=0, path='/')
        response.set_cookie('connect.sid', '', samesite='None', secure=True, httponly=True, max_age=0, path='/')
        response.set_cookie('access_token_cookie', '', samesite='None', secure=True, httponly=True, max_age=0, path='/')
        app.logger.info(f"🟢 Login successful for user_id: {user_id}, role: {user_role}")
        return response

    except Exception as e:
        app.logger.error(f"🔥 Login Error: {str(e)}", exc_info=True)
        response = jsonify({'error': 'An unexpected error occurred. Please try again later.'})
        response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', 'https://www.newcollab.co')
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        return response, 500
    finally:
        cursor.close()
        release_db_connection(conn)


@app.route('/logout', methods=['POST'])
def logout():
    try:
        session.clear()
        response = jsonify({"message": "Logged out successfully"})
        response.headers['Access-Control-Allow-Origin'] = 'http://localhost:3000'
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        response.headers['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
        response.set_cookie('session', '', expires=0, httponly=True, samesite='None', secure=False)
        return response, 200
    except Exception as e:
        app.logger.error(f"🔥 Logout Error: {str(e)}")
        return jsonify({'error': str(e)}), 500

@app.route('/logout', methods=['OPTIONS'])
def logout_options():
    response = jsonify({"message": "CORS preflight successful"})
    response.headers['Access-Control-Allow-Origin'] = 'http://localhost:3000'
    response.headers['Access-Control-Allow-Credentials'] = 'true'
    response.headers['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
    response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
    return response, 200


@app.route('/profile', methods=['GET', 'OPTIONS'])
def get_profile():
    if request.method == 'OPTIONS':
        response = jsonify({'success': True})
        response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', 'https://www.newcollab.co')
        response.headers['Access-Control-Allow-Methods'] = 'GET, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        return response, 200

    _maybe_restore_user_session_from_redis()

    user_id = session.get('user_id')
    user_role = session.get('user_role', 'creator')
    creator_id = session.get('creator_id')
    brand_id = session.get('brand_id')

    if not user_id:
        app.logger.warning(f"❌ Session expired or invalid: No user_id in session")
        # Do not Set-Cookie an empty host-only SID — that overwrites a login
        # cookie just set by a parallel /google-signup or /login request.
        _abandon_empty_session()
        response = jsonify({
            'error': 'Session expired',
            'code': 'SESSION_EXPIRED',
            'message': 'Your session has expired. Please log in again.',
            'action': 'redirect_login'
        })
        response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', 'https://www.newcollab.co')
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        return response, 401

    app.logger.info(f"✅ Fetching profile for user_id={user_id}, role={user_role}, creator_id={creator_id}, brand_id={brand_id}")

    # Retry logic for transient SSL/connection errors
    max_retries = 2
    last_error = None

    for attempt in range(max_retries):
        conn = None
        cursor = None
        try:
            conn = get_db_connection()
            if not conn:
                app.logger.error("🔥 Database connection failed")
                response = jsonify({'error': 'Database connection failed'})
                response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', 'https://www.newcollab.co')
                response.headers['Access-Control-Allow-Credentials'] = 'true'
                return response, 500

            cursor = conn.cursor(cursor_factory=RealDictCursor)
            cursor.execute('SELECT id, email, phone, country FROM users WHERE id = %s', (user_id,))
            user_data = cursor.fetchone()
            if not user_data:
                app.logger.error(f"🔥 User not found: user_id={user_id}")
                response = jsonify({'error': 'User not found'})
                response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', 'https://www.newcollab.co')
                response.headers['Access-Control-Allow-Credentials'] = 'true'
                return response, 404

            profile_data = {
                **user_data,
                'user_id': user_id,  # Ensure user_id is always present for frontend
                'user_role': user_role,
                'creator_id': creator_id,
                'brand_id': brand_id,
                'email_verified': not (user_role == 'creator' and _email_code_pending(user_id)),
            }

            if user_role == 'creator':
                creator_country.ensure_schema(cursor)
                cursor.execute('SELECT id, bio, followers_count, * FROM creators WHERE user_id = %s', (user_id,))
                creator_data = cursor.fetchone() or {}
                profile_data.update(creator_data)
                # 'country' stays the users.country name older screens read; the code lives in country_code.
                profile_data['country'] = user_data.get('country')
                profile_data.update(creator_country.response_fields(
                    creator_data.get('country'), creator_data.get('country_other'), user_data.get('country')))

                # Log approval status for debugging
                app.logger.info(f"🔍 Creator approval_status: {creator_data.get('approval_status')} for user_id={user_id}")

                # Add computed media kit fields
                if creator_data:
                    creator_id_val = creator_data.get('id')
                    username = creator_data.get('username')
                    kit_published = creator_data.get('kit_published', False)

                    # Count portfolio posts
                    post_count = 0
                    try:
                        cursor.execute('SELECT COUNT(*) as count FROM portfolio_posts WHERE creator_id = %s', (creator_id_val,))
                        result = cursor.fetchone()
                        post_count = result['count'] if result else 0
                    except:
                        pass  # Table may not exist

                    # has_media_kit = kit is published AND has at least 1 post
                    profile_data['has_media_kit'] = bool(kit_published and post_count > 0)
                    profile_data['media_kit_url'] = f"https://newcollab.co/kit/{username}" if username else None
                    profile_data['portfolio_post_count'] = post_count
                    # New creators must record their 30-second intro before review (onboarding sends them back).
                    try:
                        from services.creator_intro import intro_required_for
                        profile_data['intro_required'] = intro_required_for(conn, user_id)
                    except Exception:
                        profile_data['intro_required'] = False
            else:  # brand
                cursor.execute('SELECT *, logo AS image_profile FROM brands WHERE user_id = %s', (user_id,))
                brand_data = cursor.fetchone() or {}
                profile_data.update(brand_data)

            # Log approval status being returned
            app.logger.info(f"🔍 Profile response includes approval_status: {profile_data.get('approval_status')}")

            response = jsonify(profile_data)
            response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', 'https://www.newcollab.co')
            response.headers['Access-Control-Allow-Credentials'] = 'true'
            return response, 200

        except OperationalError as e:
            last_error = e
            app.logger.warning(f"🔄 Database connection error on attempt {attempt + 1}/{max_retries}: {str(e)}")
            if attempt < max_retries - 1:
                import time
                time.sleep(0.5)  # Brief pause before retry
                continue
            # Fall through to error handling after all retries exhausted
        except Exception as e:
            app.logger.error(f"🔥 Error fetching profile: {str(e)}")
            response = jsonify({'error': str(e)})
            response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', 'https://www.newcollab.co')
            response.headers['Access-Control-Allow-Credentials'] = 'true'
            return response, 500
        finally:
            if cursor:
                try:
                    cursor.close()
                except:
                    pass
            if conn:
                try:
                    conn.close()
                except:
                    pass

    # All retries exhausted for OperationalError
    app.logger.error(f"🔥 Database connection failed after {max_retries} attempts: {str(last_error)}")
    response = jsonify({'error': 'Database connection temporarily unavailable. Please try again.'})
    response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', 'https://www.newcollab.co')
    response.headers['Access-Control-Allow-Credentials'] = 'true'
    return response, 503

# Event Tracking Endpoint - Logs user interactions for analytics
@app.route('/api/track-event', methods=['POST', 'OPTIONS'])
def track_event():
    """Track user interaction events for Clarity integration and conversion optimization"""
    if request.method == 'OPTIONS':
        response = jsonify({'success': True})
        response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', 'https://www.newcollab.co')
        response.headers['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        return response, 200

    try:
        data = request.get_json() or {}
        event = data.get('event')
        location = data.get('location')
        user_id = data.get('user_id')

        # Log the event (can be enhanced to store in database later)
        app.logger.info(f"[TRACKING] Event: {event}, Location: {location}, User: {user_id}")

        # Optional: Store in database if tracking table exists
        # For now, just return success
        response = jsonify({'success': True, 'tracked': True})
        response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', 'https://www.newcollab.co')
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        return response, 200

    except Exception as e:
        app.logger.error(f"🔥 Error tracking event: {str(e)}")
        response = jsonify({'success': False, 'error': str(e)})
        response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', 'https://www.newcollab.co')
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        return response, 500

# Session Data Endpoint - Returns current session contents for debugging and frontend sync
@app.route('/api/session', methods=['GET', 'OPTIONS'])
def get_session():
    """Read-only session check - does not trigger session save"""
    if request.method == 'OPTIONS':
        response = jsonify({'success': True})
        response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', 'https://www.newcollab.co')
        response.headers['Access-Control-Allow-Methods'] = 'GET, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        return response, 200

    session_contents = {
        'user_id': session.get('user_id'),
        'user_role': session.get('user_role'),
        'creator_id': session.get('creator_id'),
        'brand_id': session.get('brand_id')
    }
    # Read-only: do not mint an empty SID that can overwrite a just-set login cookie.
    if not session_contents['user_id']:
        _abandon_empty_session()
    else:
        session.modified = False

    # Only log occasionally to reduce noise
    # app.logger.info(f"🔍 Session contents requested: {session_contents}")

    response = jsonify({'session_contents': session_contents})
    response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', 'https://www.newcollab.co')
    response.headers['Access-Control-Allow-Credentials'] = 'true'
    return response, 200

# Profile Image Upload Endpoint
@app.route('/profile/update-image', methods=['POST', 'OPTIONS'])
def update_profile_image():
    if request.method == 'OPTIONS':
        response = make_response()
        origin = request.headers.get('Origin', '')
        allowed = ['https://app.newcollab.co', 'https://newcollab.co', 'http://localhost:3000']
        response.headers['Access-Control-Allow-Origin'] = origin if origin in allowed else 'https://app.newcollab.co'
        response.headers['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization, X-CSRF-Token'
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        return response, 200
    try:
        if 'image' not in request.files:
            return jsonify({'error': 'No image file part'}), 400

        file = request.files['image']
        if not file or not allowed_file(file.filename):
            return jsonify({'error': 'Invalid file type'}), 400

        # Upload to Supabase
        file_url = upload_file_to_supabase(file, SUPABASE_BUCKET)
        if not file_url:
            return jsonify({'error': 'Failed to upload image'}), 500

        user_id = session.get('user_id')
        user_role = session.get('user_role')

        if not user_id or not user_role:
            return jsonify({"error": "Unauthorized access"}), 403

        conn = get_db_connection()
        cursor = conn.cursor()

        if user_role == 'creator':
            cursor.execute("UPDATE creators SET image_profile = %s WHERE user_id = %s", (file_url, user_id))
        elif user_role == 'brand':
            cursor.execute("UPDATE brands SET logo = %s WHERE user_id = %s", (file_url, user_id))
        else:
            return jsonify({'error': 'Invalid user role'}), 400

        conn.commit()
        return jsonify({'message': 'Profile image updated successfully', 'file_url': file_url}), 200
    except Exception as e:
        app.logger.error(f"Error updating profile image: {e}")
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cursor' in locals() and cursor:
            cursor.close()
        if 'conn' in locals() and conn:
            conn.close()

# File Upload Endpoint
@app.route('/upload-file', methods=['POST'])
def upload_file():
    if not session.get('user_id'):
        return jsonify({'error': 'Authentication required'}), 401
    try:
        if 'file' not in request.files:
            return jsonify({'error': 'No file provided'}), 400

        file = request.files['file']
        if not file or not allowed_file(file.filename):
            return jsonify({'error': 'Invalid file type'}), 400

        file_url = upload_file_to_supabase(file, SUPABASE_BUCKET)
        if not file_url:
            return jsonify({'error': 'Failed to upload file'}), 500

        return jsonify({'message': 'File uploaded successfully', 'file_url': file_url}), 200
    except Exception as e:
        print(f"Error uploading file: {e}")
        return jsonify({'error': str(e)}), 500

# Test Supabase Connection
@app.route('/profile/update', methods=['PUT'])
def update_profile():
    try:
        user_id = session.get("user_id")
        user_role = session.get("user_role")
        if not user_id or not user_role:
            return jsonify({"error": "Unauthorized access"}), 403

        conn = get_db_connection()
        cursor = conn.cursor()

        file_url = None
        if 'image' in request.files:
            image = request.files['image']
            if not image or not allowed_file(image.filename):
                conn.close()
                return jsonify({'error': 'Use a JPG, PNG or WEBP image'}), 400
            file_url = upload_file_to_supabase(image, SUPABASE_BUCKET)
            if not file_url:
                conn.close()
                return jsonify({'error': 'Failed to upload image'}), 500
            if user_role == 'creator':
                cursor.execute("UPDATE creators SET image_profile = %s WHERE user_id = %s", (file_url, user_id))
            elif user_role == 'brand':
                cursor.execute("UPDATE brands SET logo = %s WHERE user_id = %s", (file_url, user_id))
            else:
                conn.close()
                return jsonify({"error": "Invalid user role"}), 400

        if 'bio' in request.form:
            bio = request.form.get('bio')
            if user_role == 'creator':
                cursor.execute("UPDATE creators SET bio = %s WHERE user_id = %s", (bio, user_id))
            elif user_role == 'brand':
                cursor.execute("UPDATE brands SET description = %s WHERE user_id = %s", (bio, user_id))

        conn.commit()
        cursor.close()
        conn.close()

        return jsonify({"message": "Profile updated successfully", "file_url": file_url, "file_path": file_url}), 200

    except Exception as e:
        app.logger.error(f"Error updating profile: {e}")
        return jsonify({"error": "Failed to update profile"}), 500

    
def _mask_email(email):
    """'team+555@newcollab.co' -> 'te•••@newcollab.co'."""
    email = str(email or "").strip()
    if "@" not in email:
        return ""
    local, domain = email.split("@", 1)
    return f"{local[:2]}•••@{domain}"


def _clean_person_name(value):
    """Names land in emails we send from our domain: no markup or links, so a signup can't turn our
    verification email into a phishing email."""
    text = re.sub(r"[<>\"'`{}\\]", "", str(value or ""))
    text = re.sub(r"(?i)\b(?:https?://|www\.)\S*", "", text)
    return re.sub(r"\s+", " ", text).strip()[:60]


def _norm_email(value):
    return str(value or "").strip().lower()


# Creator columns never returned by listing/profile routes: contact details, addresses, tokens, billing.
_PRIVATE_CREATOR_FIELD = re.compile(
    r"ship|address|street|postal|zip|phone|token|oauth|stripe|password|secret|email|birth|session|gmail|"
    r"paypal|payout|iban|bank|tax|ip_addr|full_name|legal", re.I)


def _public_creator(row):
    return {k: v for k, v in dict(row or {}).items() if not _PRIVATE_CREATOR_FIELD.search(str(k))}


@app.route('/creators', methods=['GET'])
def get_creators():
    if not session.get('user_id'):
        return jsonify({'error': 'Authentication required'}), 401
    try:
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        cursor.execute('SELECT * FROM creators')
        creators = [_public_creator(r) for r in cursor.fetchall()]
        conn.close()

        return jsonify(creators)
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/profile/onboarding', methods=['POST', 'OPTIONS'])
def complete_profile():
    if request.method == 'OPTIONS':
        response = jsonify({'success': True})
        response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', '*')
        response.headers['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization, X-CSRF-Token'
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        return response, 200

    try:
        app.logger.info(f"🎯 Profile onboarding request received")
        app.logger.info(f"Request content type: {request.content_type}")
        app.logger.info(f"Is JSON: {request.is_json}")

        # Handle both JSON and form data
        if request.is_json:
            data = request.get_json()
        else:
            data = request.form

        app.logger.info(f"Data keys received: {list(data.keys())}")

        # Try to get user_id from session first
        user_id = session.get('user_id')
        app.logger.info(f"User ID from session: {user_id}")

        # Only the signed-in user can complete their own profile: a user_id or email in the body would let
        # anyone take over any account (and get a session for it).
        if not user_id:
            response = jsonify({'error': 'Not authenticated'})
            return response, 401

        app.logger.info(f"👤 Profile onboarding for user_id: {user_id}")

        # Required profile fields
        required_fields = ['bio', 'username']
        missing_fields = [field for field in required_fields if not data.get(field)]
        if missing_fields:
            response = jsonify({'error': f'Missing required fields: {", ".join(missing_fields)}'})
            response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', '*')
            response.headers['Access-Control-Allow-Credentials'] = 'true'
            return response, 400

        # Get all profile fields from JSON data
        bio = data.get('bio')
        username = data.get('username')
        primary_age_range = data.get('primaryAgeRange')
        regions = data.get('regions', '[]')
        try:
            onboarding_country = creator_country.validate(data.get('country'), data.get('country_other'))
        except CountryError as country_err:
            return jsonify({'error': str(country_err)}), 400
        if onboarding_country[0]:
            regions = creator_country.regions_json(onboarding_country[0])
        interests = data.get('interests', '[]')
        social_links = data.get('socialLinks', '[]')
        portfolio_links = data.get('portfolioLinks', '[]')
        total_posts = int(data.get('totalPosts', 0))
        total_views = int(data.get('totalViews', 0))
        total_likes = int(data.get('totalLikes', 0))
        total_comments = int(data.get('totalComments', 0))
        total_shares = int(data.get('totalShares', 0))

        # Parse JSON fields
        import json
        try:
            social_links_list = json.loads(social_links)
        except Exception:
            social_links_list = []

        # Normalize all social handles in the list
        for link in social_links_list:
            if link.get('handle'):
                raw_handle = link['handle']
                link['handle'] = normalize_social_handle(raw_handle, link.get('platform'))
                if raw_handle != link['handle']:
                    app.logger.info(f"📝 Handle normalized: '{raw_handle}' -> '{link['handle']}'")

        # Update social_links JSON with normalized handles
        social_links = json.dumps(social_links_list)

        try:
            platforms = [link.get('platform') for link in social_links_list if link.get('platform')]
            followers_count = sum(int(link.get('followersCount', 0)) for link in social_links_list if str(link.get('followersCount', '')).isdigit())
        except Exception:
            platforms = []
            followers_count = 0

        # Engagement rate calculation
        engagement_rate = (
            round((total_likes + total_comments + total_shares) / total_views * 100, 2)
            if total_views > 0 else 0.0
        )
        if engagement_rate >= 1000:
            engagement_rate = 999.99

        # Handle image upload
        profile_pic_url = None
        if 'imageProfile' in request.files:
            file = request.files['imageProfile']
            if not allowed_file(file.filename):
                return jsonify({'error': 'Invalid file format. Only PNG, JPEG, or JPG allowed'}), 400
            profile_pic_url = upload_file_to_supabase(file, SUPABASE_BUCKET)

        # Get database connection
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        # Check if creator profile exists
        cursor.execute("SELECT id FROM creators WHERE user_id = %s", (user_id,))
        creator = cursor.fetchone()

        if creator:
            # Update existing creator profile
            cursor.execute(
                '''
                UPDATE creators
                SET username=%s, bio=%s, image_profile=%s, social_links=%s, portfolio_links=%s,
                    primary_age_range=%s, regions=%s, niche=%s, total_posts=%s, total_views=%s,
                    total_likes=%s, total_comments=%s, total_shares=%s, followers_count=%s,
                    platforms=%s, engagement_rate=%s
                WHERE user_id=%s
                RETURNING id
                ''',
                (
                    username, bio, profile_pic_url, social_links, portfolio_links,
                    primary_age_range, regions, interests, total_posts, total_views,
                    total_likes, total_comments, total_shares, followers_count,
                    json.dumps(platforms), engagement_rate, user_id
                )
            )
            result = cursor.fetchone()
            if result and interests:
                creator_id = result['id']
                sync_niche_to_pr_wishlist(creator_id, interests, conn)
        else:
            # Insert new creator profile
            cursor.execute(
                '''
                INSERT INTO creators (
                    user_id, username, bio, image_profile, social_links, portfolio_links,
                    primary_age_range, regions, niche, total_posts, total_views,
                    total_likes, total_comments, total_shares, followers_count,
                    platforms, engagement_rate
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                ''',
                (
                    user_id, username, bio, profile_pic_url, social_links, portfolio_links,
                    primary_age_range, regions, interests, total_posts, total_views,
                    total_likes, total_comments, total_shares, followers_count,
                    json.dumps(platforms), engagement_rate
                )
            )
            result = cursor.fetchone()
            if result and interests:
                creator_id = result['id']
                sync_niche_to_pr_wishlist(creator_id, interests, conn)

        if onboarding_country[0]:
            creator_country.save_country(cursor, user_id, *onboarding_country)
        conn.commit()

        # Set session
        if not session.get('user_id'):
            session['user_id'] = user_id

        cursor.execute("SELECT id FROM creators WHERE user_id = %s", (user_id,))
        creator_row = cursor.fetchone()
        if creator_row:
            session['creator_id'] = creator_row['id']

        if not session.get('role'):
            cursor.execute("SELECT role FROM users WHERE id = %s", (user_id,))
            user_role_row = cursor.fetchone()
            if user_role_row:
                session['role'] = user_role_row['role']

        session.modified = True

        # Send lifecycle welcome email after profile completion
        try:
            if creator_row:
                cursor.execute("SELECT email, first_name FROM users WHERE id = %s", (user_id,))
                user_for_welcome = cursor.fetchone()
                if user_for_welcome:
                    app.logger.info(f"🎉 Sending lifecycle welcome email for creator_id: {creator_row['id']}")
                    success, msg = trigger_welcome_email(
                        creator_id=creator_row['id'],
                        email=user_for_welcome.get('email', ''),
                        first_name=user_for_welcome.get('first_name')
                    )
                    if success:
                        app.logger.info(f"✅ Lifecycle welcome email sent: {msg}")
                    else:
                        app.logger.warning(f"⚠️ Lifecycle welcome email skipped: {msg}")
        except Exception as welcome_error:
            app.logger.error(f"⚠️ Failed to send welcome email for user_id {user_id}: {str(welcome_error)}")
            # Continue - welcome email failure shouldn't break onboarding

        base_url = get_base_url()
        response = jsonify({
            'message': 'Profile completed!',
            'redirect_url': f'{base_url}/creator/dashboard/for-you'
        })
        response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', '*')
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        return response, 200

    except Exception as e:
        app.logger.error(f"🔥 Error completing profile: {str(e)}")
        if 'conn' in locals():
            conn.rollback()
        if isinstance(e, psycopg2.errors.UniqueViolation) or 'duplicate key value violates unique constraint "username"' in str(e):
            error_response = jsonify({'error': 'This username is already taken. Please choose another.'})
            error_response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', '*')
            error_response.headers['Access-Control-Allow-Credentials'] = 'true'
            return error_response, 409
        error_response = jsonify({'error': str(e)})
        error_response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', '*')
        error_response.headers['Access-Control-Allow-Credentials'] = 'true'
        return error_response, 500
    finally:
        if 'cursor' in locals():
            cursor.close()
        if 'conn' in locals():
            conn.close()


# ============================================================================
# SOCIAL HANDLE VALIDATION
# ============================================================================

@app.route('/api/check-social-handle', methods=['POST', 'OPTIONS'])
def check_social_handle():
    """
    Check if a social handle is already registered (prevent multi-account abuse).
    Called during onboarding before step1 submission.
    """
    if request.method == 'OPTIONS':
        response = jsonify({'success': True})
        response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', '*')
        response.headers['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        return response, 200

    try:
        user_id = session.get('user_id')
        if not user_id:
            return jsonify({'error': 'Not authenticated'}), 401

        data = request.get_json() or {}
        handle = data.get('handle', '').strip().lower()
        platform = data.get('platform', '').lower()

        if not handle or not platform:
            return jsonify({'exists': False})

        conn = get_db_connection()
        cursor = conn.cursor()

        # Check using the new unified social_handle column (from social verification migration)
        # Also check legacy platform-specific columns as fallback
        try:
            # First try the new generic social_handle column
            cursor.execute('''
                SELECT c.id, c.user_id
                FROM creators c
                WHERE LOWER(social_handle) = %s
                  AND (social_platform = %s OR social_platform IS NULL)
                  AND c.user_id != %s
            ''', (handle, platform, user_id))
            existing = cursor.fetchone()

            # If not found, also check legacy columns if they exist
            if not existing:
                platform_columns = {
                    'instagram': 'instagram_handle',
                    'tiktok': 'tiktok_handle',
                    'youtube': 'youtube_url',
                    'pinterest': 'pinterest_handle',
                    'twitter': 'twitter_handle',
                    'blog': 'blog_url',
                }
                column = platform_columns.get(platform)
                if column:
                    try:
                        cursor.execute(f'''
                            SELECT c.id, c.user_id
                            FROM creators c
                            WHERE LOWER({column}) = %s AND c.user_id != %s
                        ''', (handle, user_id))
                        existing = cursor.fetchone()
                    except Exception:
                        # Column doesn't exist, that's fine
                        pass

        except Exception as e:
            app.logger.warning(f"Social handle check error (non-fatal): {e}")
            existing = None

        cursor.close()
        conn.close()

        return jsonify({'exists': existing is not None})

    except Exception as e:
        app.logger.error(f"Error checking social handle: {e}")
        return jsonify({'exists': False})


# ============================================================================
# ONBOARDING SURVEY — segment / intent / pain (stored on creators.onboarding_survey)
# ============================================================================

ONBOARDING_SURVEY_VERSION = 1
VALID_SURVEY_SEGMENTS = frozenset({
    'just_starting', 'early_stage', 'growing', 'established', 'is_brand',
})
VALID_SURVEY_INTENTS = frozenset({
    'gifted_pr', 'paid_ugc', 'retainer', 'simple_portfolio', 'discovery',
    'sell_organic', 'learn', 'other',
})
VALID_SURVEY_PAINS = frozenset({
    'no_replies', 'writing_pitches', 'finding_brands', 'no_portfolio',
    'pricing', 'content_ideas', 'low_views', 'other',
})


def _ensure_onboarding_survey_column(cursor):
    """Idempotent for environments that have not run the migration yet."""
    from services.pg_hotpath_schema import ensure_columns
    ensure_columns(cursor, "creators", {"onboarding_survey": "JSONB NOT NULL DEFAULT '{}'::jsonb"})


def _parse_onboarding_survey(raw):
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    return {}


def _get_or_create_creator_for_survey(cursor, user_id):
    cursor.execute(
        "SELECT id, onboarding_survey FROM creators WHERE user_id = %s",
        (user_id,),
    )
    row = cursor.fetchone()
    if row:
        return row['id'], _parse_onboarding_survey(row.get('onboarding_survey'))

    cursor.execute("SELECT email FROM users WHERE id = %s", (user_id,))
    user_row = cursor.fetchone()
    if not user_row:
        return None, {}

    temp_username = (user_row.get('email') or 'creator').split('@')[0][:50]
    cursor.execute(
        """
        INSERT INTO creators (user_id, username)
        VALUES (%s, %s)
        RETURNING id
        """,
        (user_id, temp_username),
    )
    return cursor.fetchone()['id'], {}


def _merge_onboarding_survey(existing, patch):
    merged = dict(existing or {})
    merged['version'] = ONBOARDING_SURVEY_VERSION

    if 'segment' in patch:
        seg = (patch.get('segment') or '').strip()
        merged['segment'] = seg if seg in VALID_SURVEY_SEGMENTS else None

    if 'intent' in patch:
        intent = [v for v in (patch.get('intent') or []) if v in VALID_SURVEY_INTENTS]
        merged['intent'] = intent[:3]

    if 'intent_other' in patch:
        merged['intent_other'] = (patch.get('intent_other') or '').strip()[:500]

    if 'pain' in patch:
        pain = [v for v in (patch.get('pain') or []) if v in VALID_SURVEY_PAINS]
        merged['pain'] = pain[:3]

    if 'pain_other' in patch:
        merged['pain_other'] = (patch.get('pain_other') or '').strip()[:500]

    if patch.get('skipped'):
        merged['skipped'] = True
        merged['skipped_at'] = datetime.datetime.utcnow().isoformat() + 'Z'
        if patch.get('skipped_at_step'):
            merged['skipped_at_step'] = int(patch['skipped_at_step'])

    if patch.get('complete'):
        merged['completed_at'] = datetime.datetime.utcnow().isoformat() + 'Z'
        merged['skipped'] = False

    return merged


@app.route('/api/user/onboarding/survey', methods=['GET', 'POST', 'OPTIONS'])
def onboarding_survey():
    if request.method == 'OPTIONS':
        return _cors_options_response()

    if request.method == 'GET':
        try:
            user_id = session.get('user_id')
            if not user_id:
                return jsonify({'error': 'Not authenticated'}), 401

            conn = get_db_connection()
            cursor = conn.cursor(cursor_factory=RealDictCursor)
            _ensure_onboarding_survey_column(cursor)
            conn.commit()

            cursor.execute(
                """
                SELECT c.onboarding_survey, u.first_name
                FROM creators c
                RIGHT JOIN users u ON u.id = c.user_id
                WHERE u.id = %s
                """,
                (user_id,),
            )
            row = cursor.fetchone() or {}
            survey = _parse_onboarding_survey(row.get('onboarding_survey'))
            conn.close()

            completed = bool(survey.get('completed_at'))
            skipped = bool(survey.get('skipped'))
            return jsonify({
                'survey': survey,
                'completed': completed,
                'skipped': skipped,
                'done': completed or skipped,
                'first_name': row.get('first_name') or '',
            }), 200
        except Exception as e:
            app.logger.error(f"Error loading onboarding survey: {e}")
            if 'conn' in locals():
                conn.close()
            return jsonify({'error': str(e)}), 500

    try:
        user_id = session.get('user_id')
        if not user_id:
            return jsonify({'error': 'Not authenticated'}), 401

        data = request.get_json() or {}
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        _ensure_onboarding_survey_column(cursor)

        creator_id, existing = _get_or_create_creator_for_survey(cursor, user_id)
        if not creator_id:
            conn.close()
            return jsonify({'error': 'User not found'}), 404

        merged = _merge_onboarding_survey(existing, data)
        cursor.execute(
            "UPDATE creators SET onboarding_survey = %s WHERE id = %s",
            (json.dumps(merged), creator_id),
        )
        conn.commit()

        session['creator_id'] = creator_id
        session.modified = True

        cursor.execute("SELECT first_name FROM users WHERE id = %s", (user_id,))
        user_row = cursor.fetchone()
        conn.close()

        return jsonify({
            'ok': True,
            'survey': merged,
            'completed': bool(merged.get('completed_at')),
            'skipped': bool(merged.get('skipped')),
            'first_name': (user_row or {}).get('first_name') or '',
        }), 200
    except Exception as e:
        app.logger.error(f"Error saving onboarding survey: {e}")
        if 'conn' in locals():
            conn.rollback()
            conn.close()
        return jsonify({'error': str(e)}), 500


def _cors_options_response():
    response = jsonify({'success': True})
    response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', '*')
    response.headers['Access-Control-Allow-Methods'] = 'GET, POST, OPTIONS'
    response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
    response.headers['Access-Control-Allow-Credentials'] = 'true'
    return response, 200


# ============================================================================
# V4 ONBOARDING - Streamlined 2-step flow (replaces old 3-step)
# ============================================================================

PLATFORM_FIELD_MAP = {
    'instagram': ('instagram_handle', 'instagram_followers'),
    'tiktok':    ('tiktok_handle',    'tiktok_followers'),
    'youtube':   ('youtube_url',      'youtube_subscribers'),
    'pinterest': ('pinterest_handle', 'pinterest_monthly_views'),
    'twitter':   ('twitter_handle',   'twitter_followers'),
    'blog':      ('blog_url',         'blog_monthly_readers'),
}


@app.route('/api/user/onboarding/oauth-proof', methods=['GET'])
def onboarding_oauth_proof():
    """A TikTok/Instagram connection verified in another browser (phones), so onboarding can carry on."""
    user_id = session.get('user_id')
    if not user_id:
        return jsonify({'success': False, 'error': 'Not authenticated'}), 401
    from services import oauth_proof
    conn = get_db_connection()
    try:
        proof = oauth_proof.load(conn, user_id)
        done = False
        if proof:
            cur = conn.cursor()
            cur.execute("SELECT LOWER(COALESCE(social_handle, '')) FROM creators WHERE user_id = %s", (user_id,))
            row = cur.fetchone()
            done = bool(row and (row[0] if not isinstance(row, dict) else list(row.values())[0]) == proof['handle'].lower())
    finally:
        conn.close()
    if not proof or done:
        return jsonify({'success': True, 'proof': None})
    return jsonify({'success': True, 'proof': {'platform': proof['platform'], 'handle': proof['handle'],
                                               'followers': int(proof.get('followers') or 0),
                                               'posts': int(proof.get('posts') or 0)}})


@app.route('/api/user/onboarding/step1', methods=['POST', 'OPTIONS'])
def onboarding_step1():
    """
    V4 Onboarding Step 1: Username + Platform + Followers
    Creates or updates the creators record with basic info.
    """
    if request.method == 'OPTIONS':
        response = jsonify({'success': True})
        response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', '*')
        response.headers['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        return response, 200

    try:
        user_id = session.get('user_id')
        if not user_id:
            return jsonify({'error': 'Not authenticated'}), 401
        if _email_code_pending(user_id):
            return jsonify(EMAIL_CODE_REQUIRED), 403

        data = request.get_json() or {}
        raw_username = data.get('username', '').strip()
        platform = data.get('platform', '').lower()
        followers = int(data.get('followers', 0) or 0)
        try:
            step_country = creator_country.validate(data.get('country'), data.get('country_other'))
        except CountryError as country_err:
            return jsonify({'error': str(country_err)}), 400
        if not step_country[0] and session.get('signup_country'):
            pending = session.get('signup_country') or []
            step_country = (pending[0], pending[1] if len(pending) > 1 else None)

        # Normalize the social handle (remove URLs, @, emojis, special chars)
        username = normalize_social_handle(raw_username, platform)
        app.logger.info(f"📝 Handle normalized: '{raw_username}' -> '{username}'")

        if not username:
            return jsonify({'error': 'Username is required'}), 400
        if not platform:
            return jsonify({'error': 'Platform is required'}), 400

        from services.profile_quality import (
            ONBOARDING_PLATFORMS,
            UNSUPPORTED_ONBOARDING_PLATFORM_MESSAGE,
            resolve_verified_onboarding_followers,
        )

        if platform not in ONBOARDING_PLATFORMS:
            return jsonify({'error': UNSUPPORTED_ONBOARDING_PLATFORM_MESSAGE}), 400

        # TikTok/Instagram may have returned to another browser on a phone: its proof is kept by user too.
        if not session.get('social_verification_result') and not session.get('onboarding_quality'):
            _proof_conn = None
            try:
                from services import oauth_proof
                _proof_conn = get_db_connection()
                _proof = oauth_proof.load(_proof_conn, user_id)
                if _proof:
                    for _k, _v in oauth_proof.as_session(_proof).items():
                        session[_k] = _v
                    session.modified = True
            except Exception as proof_err:
                app.logger.warning(f"onboarding proof fallback skipped user={user_id}: {proof_err}")
            finally:
                if _proof_conn:
                    _proof_conn.close()

        try:
            followers = resolve_verified_onboarding_followers(
                username=username,
                platform=platform,
                quality_session=session.get('onboarding_quality'),
                verification_result=session.get('social_verification_result'),
                skip_follower_floor=bool(session.get('oauth_local_quality_skip')) and (
                    'localhost' in (request.host_url or '').lower()
                    or '127.0.0.1' in (request.host_url or '').lower()
                ),
            )
        except ValueError as e:
            app.logger.warning(f"⚠️ Onboarding step1 rejected @{username} on {platform}: {e}")
            return jsonify({'error': str(e)}), 400

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        # Verify user exists (prevents FK constraint violation if session has stale user_id)
        cursor.execute("SELECT id FROM users WHERE id = %s", (user_id,))
        if not cursor.fetchone():
            conn.close()
            # Clear invalid session
            session.clear()
            return jsonify({'error': 'User not found. Please log in again.'}), 401

        # Check username uniqueness. A handle held by an unfinished pending
        # account (placeholder or abandoned duplicate) is released.
        cursor.execute(
            '''
            SELECT c.id, c.approval_status, COALESCE(NULLIF(TRIM(c.niche), ''), '') AS niche, u.email AS holder_email
            FROM creators c LEFT JOIN users u ON u.id = c.user_id
            WHERE c.username = %s AND c.user_id != %s
            ''',
            (username, user_id),
        )
        holder = cursor.fetchone()
        if holder:
            if holder['approval_status'] == 'pending' and not holder['niche']:
                cursor.execute(
                    "UPDATE creators SET username = %s WHERE id = %s",
                    (f"{username[:40]}_{holder['id']}", holder['id']),
                )
                app.logger.info(f"Released handle '{username}' from unfinished creator {holder['id']}")
            else:
                conn.close()
                # They just proved they own this handle (OAuth), so tell them where it lives: usually a second
                # signup by the same creator. A masked hint only, never the full address.
                return jsonify({
                    'error': 'handle_taken',
                    'message': f"@{username} is already linked to another Newcollab account.",
                    'account_hint': _mask_email(holder.get('holder_email')),
                }), 409

        # Build social_links JSON for the primary platform
        social_links = []
        platforms_list = []
        if platform and platform in PLATFORM_FIELD_MAP:
            platforms_list = [platform]
            social_links = [{
                'platform': platform,
                'handle': username,
                'followersCount': followers
            }]

        # Check if creator profile exists
        cursor.execute("SELECT id FROM creators WHERE user_id = %s", (user_id,))
        creator = cursor.fetchone()

        # Check if we have verification result from social verification step
        verification_result = session.get('social_verification_result')
        social_verified = False
        social_platform = None
        social_handle = None
        social_follower_count = None

        if verification_result and verification_result.get('verified'):
            social_verified = True
            social_platform = verification_result.get('platform')
            profile = verification_result.get('profile', {})
            social_handle = profile.get('username', username)
            social_follower_count = profile.get('follower_count', followers)
            # Use verified follower count
            followers = social_follower_count

        # Get scraped avatar URL from session (set by onboarding_scrape)
        scraped_avatar_url = session.get('scraped_avatar_url', '')

        if creator:
            # Update existing
            if scraped_avatar_url:
                cursor.execute(
                    '''
                    UPDATE creators
                    SET username = %s, followers_count = %s, platforms = %s, social_links = %s,
                        social_platform = COALESCE(%s, social_platform),
                        social_handle = COALESCE(%s, social_handle),
                        social_follower_count = COALESCE(%s, social_follower_count),
                        social_verified = COALESCE(%s, social_verified),
                        image_profile = COALESCE(NULLIF(%s, ''), image_profile)
                    WHERE user_id = %s
                    RETURNING id
                    ''',
                    (username, followers, json.dumps(platforms_list), json.dumps(social_links),
                     social_platform, social_handle, social_follower_count, social_verified,
                     scraped_avatar_url, user_id)
                )
            else:
                cursor.execute(
                    '''
                    UPDATE creators
                    SET username = %s, followers_count = %s, platforms = %s, social_links = %s,
                        social_platform = COALESCE(%s, social_platform),
                        social_handle = COALESCE(%s, social_handle),
                        social_follower_count = COALESCE(%s, social_follower_count),
                        social_verified = COALESCE(%s, social_verified)
                    WHERE user_id = %s
                    RETURNING id
                    ''',
                    (username, followers, json.dumps(platforms_list), json.dumps(social_links),
                     social_platform, social_handle, social_follower_count, social_verified, user_id)
                )
        else:
            # Insert new creator record with scraped avatar.
            # Pending means waiting for review; the queue only lists finished profiles.
            cursor.execute(
                '''
                INSERT INTO creators (user_id, username, followers_count, platforms, social_links,
                                      social_platform, social_handle, social_follower_count, social_verified, image_profile,
                                      approval_status)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'pending')
                RETURNING id
                ''',
                (user_id, username, followers, json.dumps(platforms_list), json.dumps(social_links),
                 social_platform, social_handle, social_follower_count, social_verified, scraped_avatar_url)
            )

        creator_id = cursor.fetchone()['id']
        if step_country[0]:
            creator_country.save_country(cursor, user_id, *step_country)
            session.pop('signup_country', None)
        # SAVEPOINT is only valid inside a transaction; the shared connection runs in autocommit.
        in_transaction = not conn.autocommit
        if in_transaction:
            cursor.execute("SAVEPOINT social_backfill")
        try:
            from services.profile_refresh import backfill_social_handle
            backfill_social_handle(cursor, user_id)
        except Exception as backfill_err:
            if in_transaction:
                cursor.execute("ROLLBACK TO SAVEPOINT social_backfill")
            app.logger.warning(f"⚠️ Social handle backfill skipped for user {user_id}: {backfill_err}")
        conn.commit()

        # Update session with creator_id
        session['creator_id'] = creator_id
        try:
            apply_pending_oauth_to_creator(creator_id)
        except Exception as oauth_err:
            app.logger.warning(f"⚠️ Could not persist OAuth snapshot for creator {creator_id}: {oauth_err}")
        # Clear consumed session data
        session.pop('social_verification_result', None)
        session.pop('scraped_avatar_url', None)
        session.pop('onboarding_quality', None)
        session.modified = True

        if scraped_avatar_url:
            app.logger.info(f"📸 Applied scraped avatar to image_profile for creator {creator_id}")

        conn.close()
        return jsonify({'ok': True, 'creator_id': creator_id}), 200

    except Exception as e:
        app.logger.error(f"🔥 Error in onboarding step1: {str(e)}")
        if 'conn' in locals():
            conn.rollback()
            conn.close()
        return jsonify({'error': str(e)}), 500


def _ig_manual_review_pass(handle, reason):
    """Instagram scrape check is paused: let the handle through and leave it for manual review."""
    handle = (handle or '').lstrip('@').strip()
    app.logger.warning(f"[onboarding] IG check paused: @{handle} passed for manual review ({str(reason)[:160]})")
    session['onboarding_quality'] = {
        'handle': handle.lower(),
        'platform': 'instagram',
        'followers': 0,
        'manual_review': True,
    }
    session.modified = True
    return jsonify({
        'success': True,
        'profile': {'username': handle, 'platform': 'instagram', 'partial_scrape': True, 'manual_review': True},
        'summary': {
            'follower_count': 0,
            'follower_display': '—',
            'post_count': 0,
            'engagement_rate': 0,
            'niche': 'creator',
            'aesthetic_descriptors': [],
            'latest_post_days_ago': None,
            'partial_scrape': True,
            'inactive': False,
            'manual_review': True,
        },
        'partial_scrape': True,
        'manual_review': True,
    })


@app.route('/api/user/onboarding/scrape', methods=['POST', 'OPTIONS'])
def onboarding_scrape():
    """
    Onboarding profile scrape - fetches profile data from social media.
    Detects private profiles and returns error.
    """
    if request.method == 'OPTIONS':
        response = jsonify({'success': True})
        response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', '*')
        response.headers['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        return response, 200

    try:
        user_id = session.get('user_id')
        if not user_id:
            return jsonify({'success': False, 'error': 'Not authenticated'}), 401
        if _email_code_pending(user_id):
            return jsonify(EMAIL_CODE_REQUIRED), 403

        data = request.get_json() or {}
        handle = data.get('handle', '').strip().lstrip('@')
        platform = data.get('platform', 'instagram').lower()

        if not handle:
            return jsonify({'success': False, 'error': 'Handle is required'}), 400

        if platform not in ['instagram', 'tiktok', 'youtube']:
            return jsonify({'success': False, 'error': 'Platform must be instagram, tiktok, or youtube'}), 400

        app.logger.info(f"📱 Onboarding scrape starting for @{handle} on {platform}")

        from services.creator_profile_scraper import scrape_and_enrich_creator

        conn = get_db_connection()
        oauth_profile = None
        access_token = None
        pending = session.get('pending_oauth') if session is not None else None
        if platform == 'tiktok' and isinstance(pending, dict) and pending.get('platform') == 'tiktok':
            oauth_profile = pending
            access_token = pending.get('access_token')
            handle = (pending.get('username') or handle or '').lstrip('@')

        profile, vision_data = scrape_and_enrich_creator(
            user_id,
            handle,
            platform,
            db_conn=conn,
            skip_minimums=True,
            oauth_profile=oauth_profile,
            access_token=access_token,
            # No recent posts no longer blocks signup: they join the waitlist with a nudge to post,
            # and inactive accounts are filtered at approval.
            allow_inactive=True,
        )

        # Close connection after scrape completes
        try:
            conn.close()
        except:
            pass

        from services.onboarding_scrape_errors import onboarding_scrape_user_error

        if not profile:
            app.logger.warning(f"⚠️ Scrape returned no data for @{handle}")
            if platform == 'instagram':
                return _ig_manual_review_pass(handle, 'no data')
            return jsonify(onboarding_scrape_user_error(
                Exception(f"No {platform} data for @{handle}"), handle, platform
            )), 400

        # Check for private profile (processed profile uses 'is_public')
        is_public = profile.get('is_public', True)
        if not is_public:
            app.logger.warning(f"🔒 Private profile detected: @{handle}")
            if platform == 'instagram':
                return _ig_manual_review_pass(handle, 'private')
            return jsonify(onboarding_scrape_user_error(
                ValueError(f"Account @{handle} is private"), handle, platform
            )), 400

        # Get processed fields (normalized by scraper)
        follower_count = profile.get('follower_count', 0)
        post_count = profile.get('post_count', 0)
        latest_post_days_ago = profile.get('latest_post_days_ago', 999)

        # Check if we got meaningful data (private profiles often return 0 posts)
        if post_count == 0 and follower_count == 0:
            app.logger.warning(f"⚠️ No data returned for @{handle} - likely private")
            if platform == 'instagram':
                return _ig_manual_review_pass(handle, 'no followers or posts')
            return jsonify(onboarding_scrape_user_error(
                ValueError(f"Account @{handle} is private"), handle, platform
            )), 400

        partial_scrape = bool(profile.get('partial_scrape'))

        from services.profile_quality import fails_recency
        inactive = bool(fails_recency(latest_post_days_ago) and not partial_scrape)
        if inactive:
            app.logger.info(f"⏸️ @{handle} has no post in {latest_post_days_ago} days: waitlist with posting nudge")

        # Build summary for frontend
        # Format follower count for display
        if follower_count >= 1000000:
            follower_display = f"{follower_count / 1000000:.1f}M"
        elif follower_count >= 1000:
            follower_display = f"{follower_count / 1000:.1f}K"
        else:
            follower_display = str(follower_count)

        # Get niche from vision_data or profile
        analysis = vision_data or {}
        niche = (analysis.get('primary_niche') or
                 profile.get('primary_niche') or
                 'creator')
        aesthetic_descriptors = (analysis.get('aesthetic_descriptors') or
                                 profile.get('aesthetic_descriptors') or
                                 [])

        summary = {
            'follower_count': follower_count,
            'follower_display': follower_display,
            'post_count': post_count,
            'engagement_rate': profile.get('engagement_rate', 0),
            'niche': niche,
            'aesthetic_descriptors': aesthetic_descriptors,
            'latest_post_days_ago': latest_post_days_ago,
            'partial_scrape': partial_scrape,
            'inactive': inactive,
        }

        if partial_scrape:
            app.logger.warning(
                f"⚠️ Partial scrape for @{handle}: {follower_count} followers "
                "(Instagram wall — set IG_PROXY / INSTAGRAM_SESSIONID for full data)"
            )
        else:
            app.logger.info(f"✅ Scrape successful for @{handle}: {follower_count} followers")

        # Proof for step1: client cannot skip scrape or swap in a Pinterest/blog handle.
        session['onboarding_quality'] = {
            'handle': handle.lower().lstrip('@'),
            'platform': platform,
            'followers': int(follower_count or 0),
        }
        session.modified = True

        # Save scraped avatar URL to session for step1 to apply (row doesn't exist yet)
        avatar_url = (profile.get('avatarUrl') or
                      profile.get('avatar_url') or
                      profile.get('profile_pic_url') or '')
        if avatar_url:
            hosted = persist_social_avatar(avatar_url, dest_prefix=f"avatars/{user_id}")
            session['scraped_avatar_url'] = hosted or avatar_url
            session.modified = True
            app.logger.info(
                f"📸 Stored scraped avatar in session for user {user_id} "
                f"({'rehosted' if hosted and hosted != avatar_url else 'raw'})"
            )

        return jsonify({
            'success': True,
            'profile': profile,
            'summary': summary,
            'partial_scrape': partial_scrape,
        })

    except (ValueError, InHouseScrapeError) as e:
        from services.onboarding_scrape_errors import onboarding_scrape_user_error
        app.logger.warning(f"⚠️ Validation error in onboarding scrape: {str(e)}")
        if (locals().get('platform') or 'instagram') == 'instagram' and locals().get('handle'):
            return _ig_manual_review_pass(locals().get('handle'), e)
        return jsonify(onboarding_scrape_user_error(
            e, locals().get('handle') or '', locals().get('platform') or 'instagram'
        )), 400

    except Exception as e:
        from services.onboarding_scrape_errors import onboarding_scrape_user_error
        app.logger.error(f"🔥 Error in onboarding scrape: {str(e)}")
        if (locals().get('platform') or 'instagram') == 'instagram' and locals().get('handle'):
            return _ig_manual_review_pass(locals().get('handle'), e)
        return jsonify(onboarding_scrape_user_error(
            e, locals().get('handle') or '', locals().get('platform') or 'instagram'
        )), 400


@app.route('/api/user/onboarding/step2', methods=['POST', 'OPTIONS'])
def onboarding_step2():
    """
    Onboarding Step 2: Bio + Audience age range.
    """
    if request.method == 'OPTIONS':
        response = jsonify({'success': True})
        response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', '*')
        response.headers['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        return response, 200

    try:
        user_id = session.get('user_id')
        if not user_id:
            return jsonify({'error': 'Not authenticated'}), 401

        data = request.get_json() or {}
        bio = data.get('bio', '').strip()
        primary_age_range = data.get('primary_age_range', '').strip() or None
        regions = data.get('regions', [])
        # Country replaces regions (older clients still send regions; regions are derived from the country).
        try:
            code, other = creator_country.validate(data.get('country'), data.get('country_other'))
        except CountryError as country_err:
            return jsonify({'error': str(country_err)}), 400

        if not bio:
            return jsonify({'error': 'Bio is required'}), 400
        # Dec 2026 onboarding revamp: audience age is optional (added later in Portfolio).
        if not code and not regions:
            return jsonify({'error': 'Please choose your country'}), 400

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        if code:
            cursor.execute(
                'UPDATE creators SET bio = %s, primary_age_range = COALESCE(%s, primary_age_range) WHERE user_id = %s',
                (bio, primary_age_range, user_id)
            )
            creator_country.save_country(cursor, user_id, code, other)
        else:
            cursor.execute(
                'UPDATE creators SET bio = %s, primary_age_range = COALESCE(%s, primary_age_range), regions = %s WHERE user_id = %s',
                (bio, primary_age_range, json.dumps(regions), user_id)
            )
        conn.commit()

        conn.close()
        return jsonify({'ok': True, **creator_country.response_fields(code, other)}), 200

    except Exception as e:
        app.logger.error(f"🔥 Error in onboarding step2: {str(e)}")
        if 'conn' in locals():
            conn.close()
        return jsonify({'error': str(e)}), 500


@app.route('/api/user/onboarding/step3', methods=['POST', 'OPTIONS'])
def onboarding_step3():
    """
    Onboarding Step 3: Niche selection — marks onboarding complete.
    """
    if request.method == 'OPTIONS':
        response = jsonify({'success': True})
        response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', '*')
        response.headers['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        return response, 200

    try:
        user_id = session.get('user_id')
        if not user_id:
            return jsonify({'error': 'Not authenticated'}), 401

        data = request.get_json() or {}
        from services.creator_niches import MAX_NICHES, clean_niches, save_creator_niches
        niches = clean_niches(data.get('niches', []))

        if not niches:
            return jsonify({'error': 'Select at least one niche'}), 400
        if len(niches) > MAX_NICHES:
            return jsonify({'error': f'Pick up to {MAX_NICHES} niches'}), 400

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        # New creators record their 30-second intro before they are submitted for review (Dec 2026).
        # Creators already submitted / approved (approval_status set) are not affected.
        # Niches always save; without an intro the creator is not submitted yet (approval_status stays empty).
        # Saving the intro (PUT /api/creator/intro) submits them for review.
        from services.creator_intro import intro_required_for
        needs_intro = intro_required_for(conn, user_id)

        # Set both niche (JSON string for legacy) and creator_niches (array for For You)
        # This ensures consistency: For You page sees niches immediately
        cursor.execute(
            '''
            UPDATE creators
            SET niche = %s,
                creator_niches = %s,
                approval_status = CASE
                    WHEN %s THEN approval_status
                    WHEN approval_status IS NULL OR BTRIM(approval_status) = '' THEN 'pending'
                    ELSE approval_status
                END,
                waitlist_joined_at = CASE
                    WHEN %s THEN waitlist_joined_at
                    WHEN approval_status IS NULL OR BTRIM(approval_status) = ''
                        THEN COALESCE(waitlist_joined_at, NOW())
                    ELSE waitlist_joined_at
                END
            WHERE user_id = %s
            RETURNING id
            ''',
            (json.dumps(niches), niches, needs_intro, needs_intro, user_id)
        )
        result = cursor.fetchone()

        if not result:
            conn.close()
            return jsonify({'error': 'Creator profile not found. Complete step 1 first.'}), 400

        creator_id = result['id']
        save_creator_niches(conn, creator_id, niches, commit=False)
        sync_niche_to_pr_wishlist(creator_id, json.dumps(niches), conn)
        conn.commit()

        # Send lifecycle welcome email now that onboarding is complete
        try:
            cursor.execute("SELECT email, first_name FROM users WHERE id = %s", (user_id,))
            user_data = cursor.fetchone()
            if user_data:
                app.logger.info(f"🎉 Sending lifecycle welcome email for creator_id: {creator_id}")
                success, msg = trigger_welcome_email(
                    creator_id=creator_id,
                    email=user_data.get('email', ''),
                    first_name=user_data.get('first_name')
                )
                if success:
                    app.logger.info(f"✅ Lifecycle welcome email sent: {msg}")
                else:
                    app.logger.warning(f"⚠️ Lifecycle welcome email skipped: {msg}")
        except Exception as welcome_error:
            app.logger.error(f"⚠️ Failed to send welcome email: {str(welcome_error)}")

        conn.close()
        base_url = get_base_url()
        # Default landing is For You (AI Manager band invites deeper coaching)
        land_manager = os.getenv("AI_MANAGER_POST_ONBOARDING_LANDING_V1", "0") == "1"
        landing = (
            f'{base_url}/creator/dashboard/pr-ready?onboarding=true'
            if land_manager
            else f'{base_url}/creator/dashboard/for-you'
        )
        return jsonify({'ok': True, 'redirect': landing, 'intro_required': bool(needs_intro)}), 200

    except Exception as e:
        app.logger.error(f"🔥 Error in onboarding step3: {str(e)}")
        if 'conn' in locals():
            conn.rollback()
            conn.close()
        return jsonify({'error': str(e)}), 500


@app.route('/api/user/profile-completeness', methods=['GET', 'OPTIONS'])
def get_profile_completeness():
    """
    Returns profile completeness data for the completeness widget.
    Reads actual DB state so it works for both new and existing users.
    """
    if request.method == 'OPTIONS':
        response = jsonify({'success': True})
        response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', '*')
        response.headers['Access-Control-Allow-Methods'] = 'GET, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        return response, 200

    try:
        user_id = session.get('user_id')
        if not user_id:
            return jsonify({'error': 'Not authenticated'}), 401

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        # Get user data
        cursor.execute("SELECT first_name, last_name, email FROM users WHERE id = %s", (user_id,))
        user = cursor.fetchone()

        # Get creator data
        creator_country.ensure_schema(cursor)
        cursor.execute("""
            SELECT username, bio, image_profile, niche, regions, primary_age_range, followers_count,
                   country, country_other
            FROM creators WHERE user_id = %s
        """, (user_id,))
        creator = cursor.fetchone()

        conn.close()

        if not user:
            return jsonify({'error': 'User not found'}), 404

        # Parse niche/regions if they're JSON strings
        niche_val = creator.get('niche') if creator else None
        if isinstance(niche_val, str):
            try:
                niche_val = json.loads(niche_val)
            except:
                pass

        regions_val = creator.get('regions') if creator else None
        if isinstance(regions_val, str):
            try:
                regions_val = json.loads(regions_val)
            except:
                pass

        # Calculate completeness
        fields = {
            'email':         bool(user.get('email')),
            'username':      bool(creator and creator.get('username')),
            'niche':         bool(niche_val and len(niche_val) > 0),
            'profile_photo': bool(creator and creator.get('image_profile')),
            'bio':           bool(creator and creator.get('bio') and len(creator.get('bio', '').strip()) > 10),
            'audience_age':  bool(creator and creator.get('primary_age_range')),
            # Country replaced the regions picker; creators who only have regions still count as done.
            'country':       bool((creator and creator.get('country')) or (regions_val and len(regions_val) > 0)),
            'name':          bool(user.get('first_name')),
        }

        completed = sum(1 for v in fields.values() if v)
        total = len(fields)
        pct = round(completed / total * 100)

        return jsonify({
            'fields': fields,
            'completed': completed,
            'total': total,
            'pct': pct,
        }), 200

    except Exception as e:
        app.logger.error(f"🔥 Error getting profile completeness: {str(e)}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/user/profile', methods=['PATCH', 'OPTIONS'])
def update_user_profile():
    """
    Update user/creator profile fields. Used by the completeness widget.
    """
    if request.method == 'OPTIONS':
        response = jsonify({'success': True})
        response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', '*')
        response.headers['Access-Control-Allow-Methods'] = 'PATCH, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        return response, 200

    try:
        user_id = session.get('user_id')
        if not user_id:
            return jsonify({'error': 'Not authenticated'}), 401

        data = request.get_json() or {}
        try:
            patch_country = creator_country.validate(data.get('country'), data.get('country_other'))
        except CountryError as country_err:
            return jsonify({'error': str(country_err)}), 400

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        # Fields that go to users table
        user_fields = ['first_name', 'last_name']
        user_updates = {k: data[k] for k in user_fields if k in data}

        if user_updates:
            set_clause = ', '.join(f"{k} = %s" for k in user_updates.keys())
            cursor.execute(
                f"UPDATE users SET {set_clause} WHERE id = %s",
                list(user_updates.values()) + [user_id]
            )

        # Fields that go to creators table
        creator_field_map = {
            'bio': 'bio',
            'age_range': 'primary_age_range',
            'primary_age_range': 'primary_age_range',
            'regions': 'regions',
            'profile_picture': 'image_profile',
            'image_profile': 'image_profile',
            'niches': 'niche',
            'niche': 'niche',
            'username': 'username',
        }

        creator_updates = {}
        for input_key, db_col in creator_field_map.items():
            if input_key in data:
                value = data[input_key]
                # JSON-encode arrays
                if isinstance(value, (list, dict)):
                    value = json.dumps(value)
                creator_updates[db_col] = value

        if patch_country[0]:
            creator_updates.pop('regions', None)  # derived from the country
        if creator_updates:
            set_clause = ', '.join(f"{k} = %s" for k in creator_updates.keys())
            cursor.execute(
                f"UPDATE creators SET {set_clause} WHERE user_id = %s",
                list(creator_updates.values()) + [user_id]
            )
        if patch_country[0]:
            creator_country.save_country(cursor, user_id, *patch_country)

        conn.commit()
        conn.close()

        body = {'ok': True}
        if patch_country[0]:
            body.update(creator_country.response_fields(*patch_country))
        return jsonify(body), 200

    except Exception as e:
        app.logger.error(f"🔥 Error updating profile: {str(e)}")
        if 'conn' in locals():
            conn.rollback()
            conn.close()
        return jsonify({'error': str(e)}), 500


@app.route('/api/user/onboarding-status', methods=['GET', 'OPTIONS'])
def get_onboarding_status():
    """
    Check if user has completed onboarding (has a creators record with niche set).
    """
    if request.method == 'OPTIONS':
        response = jsonify({'success': True})
        response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', '*')
        response.headers['Access-Control-Allow-Methods'] = 'GET, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        return response, 200

    try:
        user_id = session.get('user_id')
        if not user_id:
            return jsonify({'error': 'Not authenticated'}), 401

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        cursor.execute("""
            SELECT id, username, niche FROM creators WHERE user_id = %s
        """, (user_id,))
        creator = cursor.fetchone()
        conn.close()

        # Onboarding complete if creator exists with username and niche
        onboarding_complete = bool(
            creator and
            creator.get('username') and
            creator.get('niche')
        )

        return jsonify({
            'onboarding_complete': onboarding_complete,
            'has_username': bool(creator and creator.get('username')),
            'has_niche': bool(creator and creator.get('niche')),
        }), 200

    except Exception as e:
        app.logger.error(f"🔥 Error checking onboarding status: {str(e)}")
        return jsonify({'error': str(e)}), 500


@app.route('/creator-profile/<int:creator_id>', methods=['GET'])
def get_creator_profile(creator_id):
    if not creator_id:
        return jsonify({"error": "Creator ID is required"}), 400

    try:
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        cursor.execute("SELECT * FROM creators WHERE id = %s", (creator_id,))
        profile = cursor.fetchone()

        if not profile:
            return jsonify({"error": "Creator not found"}), 404
        profile = _public_creator(profile)

        cursor.execute("SELECT * FROM packages WHERE creator_id = %s", (creator_id,))
        offers = cursor.fetchall() or []

        cursor.execute("""
            SELECT b.name AS brand_name, b.logo AS brand_logo
            FROM bookings bk
            JOIN brands b ON bk.brand_id = b.id
            WHERE bk.creator_id = %s
        """, (creator_id,))
        collaborations = cursor.fetchall() or []

        conn.close()

        return jsonify({
            "creator": profile,
            "offers": offers,
            "collaborations": collaborations
        }), 200

    except Exception as e:
        app.logger.error(f"Error fetching creator profile: {str(e)}")
        return jsonify({"error": str(e)}), 500


@app.route('/api/marketplace/creators', methods=['GET'])
def get_marketplace_creators():
    """
    Public marketplace endpoint for browsing creators
    Supports filtering by niche and sorting by engagement rate, followers, or newest
    """
    try:
        niche = request.args.get('niche', '').strip()
        country = request.args.get('country', '').strip()
        sort_by = request.args.get('sort', 'newest')  # newest, engagement, followers
        public_only = request.args.get('public', 'true') == 'true'

        app.logger.debug(f"Marketplace filter - niche: '{niche}', country: '{country}', sort: '{sort_by}'")

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        # Debug: Check what niche values actually exist and test the filter
        if niche and niche.lower() != 'all niches':
            # First, let's see what niche values exist
            cursor.execute('''
                SELECT DISTINCT niche, COUNT(*) as count
                FROM creators
                WHERE public_profile_enabled = true
                  AND niche IS NOT NULL
                  AND niche != ''
                GROUP BY niche
                ORDER BY count DESC
                LIMIT 20
            ''')
            sample_niches = cursor.fetchall()
            app.logger.debug(f"Sample niche values in DB: {[(n['niche'], n['count']) for n in sample_niches]}")

            # Test if any niche contains our search term
            cursor.execute('''
                SELECT id, username, niche
                FROM creators
                WHERE public_profile_enabled = true
                  AND niche IS NOT NULL
                  AND niche != ''
                  AND niche ILIKE %s
                LIMIT 5
            ''', (f'%{niche}%',))
            test_results = cursor.fetchall()
            app.logger.debug(f"Test query results for '{niche}': {[(r['id'], r['username'], r['niche']) for r in test_results]}")

        # Build query
        where_clauses = []
        params = []

        if public_only:
            where_clauses.append('c.public_profile_enabled = true')

        if niche and niche.lower() != 'all niches':
            # Filter by niche. Since niche can be stored in various formats, we'll also check pr_wishlist
            # which is already mapped to valid PR categories. This gives us better matching.
            # Escape special characters for LIKE patterns (% and _)
            niche_escaped = niche.replace('%', '\\%').replace('_', '\\_')

            # Try matching in both niche and pr_wishlist columns
            where_clauses.append('''
                (
                    (
                        -- Match in niche column (various formats)
                        c.niche IS NOT NULL
                        AND c.niche != ''
                        AND (
                            LOWER(TRIM(c.niche)) = LOWER(%s)
                            OR c.niche ILIKE %s
                            OR c.niche ILIKE %s
                            OR c.niche ILIKE %s
                        )
                    )
                    OR
                    (
                        -- Match in pr_wishlist column (JSONB array of valid categories)
                        c.pr_wishlist IS NOT NULL
                        AND c.pr_wishlist::text != '[]'
                        AND c.pr_wishlist::text != 'null'
                        AND EXISTS (
                            SELECT 1
                            FROM jsonb_array_elements_text(c.pr_wishlist) AS elem
                            WHERE LOWER(TRIM(elem::text)) = LOWER(%s)
                        )
                    )
                )
            ''')
            # Match exact value in niche
            params.append(niche)
            # Match as substring in niche (handles JSON arrays and single strings)
            params.append(f'%{niche_escaped}%')
            # Match with quotes in JSON array
            params.append(f'%"{niche_escaped}"%')
            # Match with single quotes
            params.append(f"%'{niche_escaped}'%")
            # Match in pr_wishlist (exact category name)
            params.append(niche)

        creator_country.ensure_schema(cursor)
        if country and country.lower() != 'all locations':
            country_code = creator_country.normalize_code(country)
            if country_code and country_code != creator_country.OTHER:
                # ISO code or name: creators.country, falling back to users.country / regions for older rows.
                where_clauses.append(creator_country.COUNTRY_FILTER_SQL)
                params.extend(creator_country.country_filter_params(country_code))
            else:
                where_clauses.append('u.country = %s')
                params.append(country)

        where_sql = ' AND '.join(where_clauses) if where_clauses else '1=1'

        # Build ORDER BY clause
        order_by = 'c.created_at DESC'  # default: newest
        if sort_by == 'engagement':
            order_by = 'c.engagement_rate DESC NULLS LAST'
        elif sort_by == 'followers':
            order_by = 'c.followers_count DESC'
        elif sort_by == 'newest':
            order_by = 'c.created_at DESC'

        # Check if user is authenticated AND is a brand (only brands get full results)
        # Everyone else (creators, unauthenticated) gets limited to 26 as a teaser
        is_brand_user = False
        user_role = None

        # First, check session-based authentication (preferred for web app)
        session_user_id = session.get('user_id')
        session_user_role = session.get('user_role')

        if session_user_id and session_user_role:
            user_role = session_user_role
            is_brand_user = (user_role == 'brand')
            app.logger.info(f"Marketplace: User authenticated via session as {session_user_id} (role: {user_role}) - {'full results' if is_brand_user else 'limited to 26'}")
        else:
            # Fallback to JWT-based authentication
            # Check Authorization header
            auth_header = request.headers.get('Authorization', '')
            has_auth_header = auth_header and auth_header.startswith('Bearer ')

            # Check for JWT in cookies
            has_jwt_cookie = bool(request.cookies.get('access_token_cookie'))

            app.logger.debug(f"Marketplace auth check - Header: {has_auth_header}, Cookie: {has_jwt_cookie}")

            # Only try to verify if we have a token AND it's a valid JWT
            if has_auth_header or has_jwt_cookie:
                try:
                    # Use verify_jwt_in_request with optional=True
                    from flask_jwt_extended import verify_jwt_in_request
                    verify_jwt_in_request(optional=True)
                    # get_jwt_identity() will return None if optional=True and no valid token
                    identity = get_jwt_identity()
                    if identity:
                        # Get user role from database
                        cursor.execute('''
                            SELECT role FROM users WHERE id = %s
                        ''', (identity,))
                        user_result = cursor.fetchone()
                        if user_result:
                            user_role = user_result['role']
                            # Only brands get full results - creators and others are limited
                            is_brand_user = (user_role == 'brand')
                            app.logger.info(f"Marketplace: User authenticated via JWT as {identity} (role: {user_role}) - {'full results' if is_brand_user else 'limited to 26'}")
                        else:
                            app.logger.info("Marketplace: User ID found but no role - treating as public (limit 26)")
                    else:
                        app.logger.info("Marketplace: Token found but invalid/expired - treating as public (limit 26)")
                except Exception as e:
                    # Token exists but is invalid/expired - treat as not authenticated
                    app.logger.info(f"Marketplace: Authentication check failed: {str(e)} - treating as public (limit 26)")
                    is_brand_user = False
            else:
                # No token at all - definitely not authenticated
                app.logger.info("Marketplace: No auth token found - treating as public user (limit 26)")
                is_brand_user = False

        # Save original where_sql for counting total available (to show "X more available")
        count_where_sql = where_sql

        # If it's a public user (not brand), only show specific curated creators
        if not is_brand_user:
            curated_ids = [171, 170, 168, 166, 163, 154, 147, 144, 134, 115, 110, 67]
            id_list = ','.join(str(id) for id in curated_ids)

            # OVERRIDE: Ignore user filters for public view to showcase best profiles
            # Reset params to remove niche/country filters so query doesn't fail with mismatched params
            params = []

            # Force WHERE clause to only show curated IDs (and ensure public enabled)
            where_sql = f"c.public_profile_enabled = true AND c.id IN ({id_list})"

            # Force count WHERE clause to show ALL public profiles (to make total_available high)
            # This ensures the "Sign up to see X more" trigger always fires
            count_where_sql = "c.public_profile_enabled = true"

        # ALWAYS limit to 26 for non-brand users (teaser/baiter)
        # Brand users get access to all creators (limit 1000 for safety)
        limit = 26 if not is_brand_user else 1000

        app.logger.info(f"Marketplace: Applying limit of {limit} creators (is_brand_user: {is_brand_user}, user_role: {user_role})")

        # Get creators with their active projects
        # Use parameterized query for limit to ensure it's properly applied
        query = f'''
            SELECT
                c.id,
                c.username,
                c.image_profile,
                c.niche,
                c.followers_count,
                c.engagement_rate as avg_engagement_rate,
                c.bio,
                u.country,
                c.country AS country_code_raw,
                c.country_other,
                c.created_at,
                u.first_name,
                u.last_name,
                c.pr_wishlist as categories_raw,
                -- Get platforms from social_links
                c.social_links as platforms_raw
            FROM creators c
            JOIN users u ON c.user_id = u.id
            WHERE {where_sql}
            ORDER BY {order_by}
            LIMIT %s
        '''

        # Add limit to params to ensure it's properly applied
        params.append(limit)

        app.logger.debug(f"Marketplace query WHERE clause: {where_sql}")
        app.logger.debug(f"Marketplace query params: {params}")
        app.logger.info(f"Marketplace: Executing query with LIMIT {limit} (is_brand_user: {is_brand_user})")

        cursor.execute(query, params)
        creators = cursor.fetchall()

        app.logger.info(f"Marketplace: Query returned {len(creators)} creators (limit was {limit}, is_brand_user: {is_brand_user})")

        # CRITICAL: Always enforce 26 limit for non-brand users
        # This is a hard limit regardless of what the query returns
        if not is_brand_user:
            if len(creators) > 26:
                app.logger.warning(f"Marketplace: Got {len(creators)} creators but limit is 26 - truncating to 26")
            creators = creators[:26]  # Always truncate to 26 for non-brand users
            app.logger.info(f"Marketplace: Enforced 26 creator limit - returning {len(creators)} creators")

        # Get total count for non-brand users to show "more available" message
        total_count = None
        if not is_brand_user:
            count_query = f'''
                SELECT COUNT(*) as total
                FROM creators c
                JOIN users u ON c.user_id = u.id
                WHERE {count_where_sql}
            '''
            # Use params excluding the limit (which was appended last)
            cursor.execute(count_query, params[:-1])
            total_result = cursor.fetchone()
            total_count = total_result['total'] if total_result else 0

        # Get active projects for each creator (optional - table may not exist)
        for creator in creators:
            creator.update(creator_country.response_fields(
                creator.pop('country_code_raw', None), creator.pop('country_other', None), creator.get('country')))
            try:
                # Try to get from sponsor_drafts table (if it exists)
                cursor.execute('''
                    SELECT id, title, content_format, platforms, starting_bid
                    FROM sponsor_drafts
                    WHERE creator_id = %s AND status = 'published'
                    ORDER BY created_at DESC
                    LIMIT 1
                ''', (creator['id'],))
                project = cursor.fetchone()
                creator['projects'] = [project] if project else []
            except Exception as e:
                # If table doesn't exist or query fails, just set empty projects
                app.logger.debug(f"Could not fetch projects for creator {creator['id']}: {str(e)}")
                creator['projects'] = []

            # Parse platforms from social_links
            if creator.get('platforms_raw'):
                try:
                    if isinstance(creator['platforms_raw'], str):
                        platforms_data = json.loads(creator['platforms_raw'])
                    else:
                        platforms_data = creator['platforms_raw']

                    if isinstance(platforms_data, list):
                        # Filter out empty platform strings and extract all valid platforms
                        creator['platforms'] = [p.get('platform', '').strip() for p in platforms_data if p.get('platform') and p.get('platform').strip()]
                    elif isinstance(platforms_data, dict):
                        creator['platforms'] = [platforms_data.get('platform', '')] if platforms_data.get('platform') else []
                    else:
                        creator['platforms'] = []
                except:
                    creator['platforms'] = []
            else:
                creator['platforms'] = []

            # Parse categories from pr_wishlist
            if creator.get('categories_raw'):
                try:
                    categories_data = creator['categories_raw']

                    # Handle different formats: JSONB array, JSON string, or Python list
                    if isinstance(categories_data, str):
                        # Try to parse as JSON string first
                        try:
                            categories_data = json.loads(categories_data)
                        except json.JSONDecodeError:
                            # If it's not valid JSON, try to parse as a string representation
                            # e.g., '["Beauty", "Fashion"]' or '["Beauty","Fashion"]'
                            if categories_data.startswith('[') and categories_data.endswith(']'):
                                # Remove brackets and quotes, split by comma
                                # Handle both " and ' quotes, and escaped quotes
                                cleaned = categories_data[1:-1]  # Remove outer brackets
                                # Split by comma, but be careful with commas inside quotes
                                # Match quoted strings (handles both single and double quotes)
                                matches = re.findall(r'["\']([^"\']*)["\']', cleaned)
                                if matches:
                                    categories_data = [cat.strip() for cat in matches if cat.strip()]
                                else:
                                    # Fallback: simple split if regex doesn't work
                                    categories_data = [cat.strip().strip('"\'') for cat in cleaned.split(',') if cat.strip()]
                            else:
                                categories_data = []

                    # Ensure it's a list
                    if isinstance(categories_data, list):
                        # Filter out empty strings and None values
                        creator['categories'] = [cat for cat in categories_data if cat and isinstance(cat, str)]
                    elif isinstance(categories_data, dict):
                        # If it's a dict, try to extract values
                        creator['categories'] = [v for v in categories_data.values() if v and isinstance(v, str)]
                    else:
                        creator['categories'] = []
                except Exception as e:
                    app.logger.debug(f"Error parsing categories for creator {creator.get('id')}: {str(e)}")
                    creator['categories'] = []
            else:
                creator['categories'] = []

            # Convert avg_engagement_rate from Decimal to float for JSON serialization
            if creator.get('avg_engagement_rate') is not None:
                try:
                    # Convert Decimal to float
                    creator['avg_engagement_rate'] = float(creator['avg_engagement_rate'])
                except (ValueError, TypeError):
                    creator['avg_engagement_rate'] = None
            else:
                creator['avg_engagement_rate'] = None

        conn.close()

        return jsonify({
            'creators': creators,
            'filters': {
                'niche': niche if niche else None,
                'country': country if country else None,
                'sort': sort_by
            },
            'total': len(creators),
            'total_available': total_count if total_count is not None else len(creators),
            'is_limited': not is_brand_user
        }), 200

    except Exception as e:
        app.logger.error(f"Error fetching marketplace creators: {str(e)}")
        return jsonify({'error': str(e)}), 500


from services.public_brand_guard import scraper_rate_limit, strip_gated_brand_fields

@app.route('/api/public/brands/<slug>', methods=['GET'])
@scraper_rate_limit
def get_public_brand_by_slug(slug):
    """
    Public endpoint for individual brand pages with SEO optimization
    Returns comprehensive brand data including metadata for programmatic SEO
    """
    try:
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        # Get brand by slug
        cursor.execute('''
            SELECT
                id, name, slug, logo, website, description, categories,
                min_followers, max_followers, accepting_pr,
                application_url, pr_contact_email, pr_manager_name,
                response_rate, avg_response_days, product_types,
                countries_ship_to, created_at, updated_at
            FROM brands
            WHERE slug = %s AND is_visible = true
        ''', (slug,))

        brand = cursor.fetchone()

        if not brand:
            # Brand not found - try to find similar brands for better UX
            search_term = slug.replace('-', ' ').replace('_', ' ')

            cursor.execute('''
                SELECT id, name, slug, logo, min_followers, categories
                FROM brands
                WHERE is_visible = true
                  AND (
                    LOWER(name) LIKE %s
                    OR LOWER(slug) LIKE %s
                  )
                ORDER BY
                    CASE WHEN LOWER(slug) = %s THEN 0 ELSE 1 END,
                    name
                LIMIT 5
            ''', (f'%{search_term}%', f'%{search_term}%', slug))

            similar = cursor.fetchall()
            conn.close()

            return jsonify({
                'error': 'Brand not found',
                'code': 'BRAND_NOT_FOUND',
                'message': f"We couldn't find a brand matching '{slug}'.",
                'slug_searched': slug,
                'suggestions': similar if similar else [],
                'redirect': '/brands' if not similar else None
            }), 404

        # Generate SEO metadata
        follower_req = f"{brand['min_followers']:,}+" if brand['min_followers'] else "any follower count"
        categories_str = ', '.join(brand['categories']) if brand['categories'] else 'various niches'

        seo_data = {
            'title': f"{brand['name']} PR Application Form & Requirements (2026) | NewCollab",
            'description': f"Direct {brand['name']} PR application form. See requirements (min {follower_req}), PR list application process, and contact info. Micro-influencer friendly. Apply free.",
            'keywords': f"{brand['name']} PR application form, {brand['name']} PR list, {brand['name']} pr requirements, how to get {brand['name']} PR, {brand['name']} influencer, {categories_str} pr forms",
            'canonical': f"https://newcollab.co/brand/{slug}",
            'ogTitle': f"{brand['name']} PR Application Form - Requirements & How to Apply",
            'ogDescription': f"Access {brand['name']} PR application form. Minimum {follower_req}. Direct application link + PR manager contact info.",
            'ogImage': brand['logo'] or 'https://newcollab.co/og-default.png'
        }

        # Generate FAQ for GEO optimization
        faqs = [
            {
                'question': f"Does {brand['name']} send PR to micro-influencers?",
                'answer': f"Yes, {brand['name']} accepts creators with as few as {brand['min_followers']:,} followers according to NewCollab data." if brand['min_followers'] else f"Yes, NewCollab data shows {brand['name']} accepts creators at various follower counts."
            },
            {
                'question': f"How do I apply for {brand['name']} PR list?",
                'answer': f"You can apply directly through their PR application form or by contacting their PR manager. NewCollab provides direct links to both options." if brand['application_url'] or brand['pr_contact_email'] else f"Visit the {brand['name']} page on NewCollab to access application information."
            },
            {
                'question': f"What are {brand['name']} PR requirements?",
                'answer': f"Minimum followers: {brand['min_followers']:,}. They typically send {brand['product_types']} packages to creators in {categories_str}." if brand['min_followers'] and brand['product_types'] else f"Check the {brand['name']} page on NewCollab for current requirements."
            },
            {
                'question': f"How long does {brand['name']} take to respond?",
                'answer': f"{brand['name']} typically responds within {brand['avg_response_days']} business days with a {brand['response_rate']}% acceptance rate." if brand['avg_response_days'] and brand['response_rate'] else f"Response times vary. Check the {brand['name']} page on NewCollab for current data."
            }
        ]

        # Get similar brands for entity linking
        similar_brands = []
        if brand['categories']:
            cursor.execute('''
                SELECT id, name, slug, logo, min_followers
                FROM brands
                WHERE is_visible = true
                  AND id != %s
                  AND categories && %s
                ORDER BY RANDOM()
                LIMIT 6
            ''', (brand['id'], brand['categories']))
            similar_brands = cursor.fetchall()

        # Add all data to response
        brand['seo'] = seo_data
        brand['faqs'] = faqs
        brand['similarBrands'] = similar_brands

        # Generate JSON-LD structured data for Schema.org
        brand['structuredData'] = {
            "@context": "https://schema.org",
            "@type": "JobPosting",
            "title": f"{brand['name']} PR Ambassador Program",
            "description": brand['description'] or f"Join the {brand['name']} PR list and receive free products in exchange for authentic content.",
            "hiringOrganization": {
                "@type": "Organization",
                "name": brand['name'],
                "url": brand['website'],
                "logo": brand['logo']
            },
            "jobLocation": {
                "@type": "Place",
                "address": {
                    "@type": "PostalAddress",
                    "addressCountry": brand['countries_ship_to'][0] if brand.get('countries_ship_to') else "US"
                }
            },
            "qualifications": f"Minimum {brand['min_followers']:,} followers on social media" if brand['min_followers'] else "Open to creators at various follower counts",
            "employmentType": "CONTRACTOR",
            "validThrough": "2026-12-31",
            "applicantLocationRequirements": {
                "@type": "Country",
                "name": brand['countries_ship_to'] if brand.get('countries_ship_to') else ["US"]
            },
            "applicationContact": {
                "@type": "ContactPoint",
                "contactType": "PR Manager",
                "email": brand['pr_contact_email'] if brand['pr_contact_email'] else None,
                "name": brand['pr_manager_name'] if brand['pr_manager_name'] else None
            }
        }

        conn.close()
        return jsonify(strip_gated_brand_fields(brand)), 200

    except Exception as e:
        app.logger.error(f"Error fetching public brand: {str(e)}")
        if 'conn' in locals():
            conn.close()
        return jsonify({'error': str(e)}), 500


@app.route('/api/public/brands/<slug>/unlock', methods=['POST'])
def unlock_brand_access(slug):
    """
    Unlock brand contact information and application link
    Requires authentication - tracks which brands creators are interested in
    """
    print(f"\n{'='*60}")
    print(f"UNLOCK ENDPOINT CALLED - Brand: {slug}")
    print(f"{'='*60}\n")
    try:
        # Get user from JWT
        user_id = get_jwt_identity()
        if not user_id:
            return jsonify({'error': 'Authentication required'}), 401

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        # Get brand
        cursor.execute('SELECT id, name, application_url, pr_contact_email, pr_manager_name FROM brands WHERE slug = %s', (slug,))
        brand = cursor.fetchone()

        if not brand:
            conn.close()
            return jsonify({'error': 'Brand not found'}), 404

        # Get creator with subscription info
        cursor.execute('''
            SELECT id, subscription_tier, daily_unlocks_used, last_unlock_date
            FROM creators
            WHERE user_id = %s
        ''', (user_id,))
        creator = cursor.fetchone()

        if not creator:
            conn.close()
            return jsonify({'error': 'Creator profile not found'}), 404

        creator_id = creator['id']
        tier = creator.get('subscription_tier') or 'free'

        app.logger.info(f"🔍 Unlock request - Creator ID: {creator_id}, Tier: {tier}")

        # Check daily unlock limit for FREE users only
        if tier == 'free':
            from datetime import date
            today = date.today()
            last_unlock = creator.get('last_unlock_date')
            daily_unlocks = creator.get('daily_unlocks_used', 0)

            app.logger.info(f"🔍 Free user quota check - Current: {daily_unlocks}/5, Last unlock: {last_unlock}, Today: {today}")

            # Reset if it's a new day
            if last_unlock is None or last_unlock != today:
                daily_unlocks = 0
                app.logger.info(f"🔄 Resetting daily counter (new day or first unlock)")

            # Check if limit reached
            DAILY_LIMIT = 5
            if daily_unlocks >= DAILY_LIMIT:
                app.logger.warning(f"🚫 Quota limit reached for creator {creator_id}")
                conn.close()
                return jsonify({
                    'error': f"You've used all {DAILY_LIMIT} free application forms today. Come back tomorrow, or go Pro and Polly runs your week: pitches from your Gmail, follow-ups, and the reply that turns a yes into paid. Applications are unlimited.",
                    'upgrade_required': True,
                    'current_count': daily_unlocks,
                    'limit': DAILY_LIMIT
                }), 403

        # Save to wishlist/pipeline. Do not write brand_unlocks here — that table
        # is the monthly PR pack quota. Old public-directory brands are a
        # different id space and were stealing free pack credits.
        cursor.execute('''
            INSERT INTO creator_pipeline (creator_id, brand_id, status, created_at)
            VALUES (%s, %s, 'interested', NOW())
            ON CONFLICT (creator_id, brand_id) DO UPDATE SET updated_at = NOW()
        ''', (creator_id, brand['id']))

        is_new_unlock = False

        # Increment total_unlocks counter on users table (only for NEW unlocks)
        if is_new_unlock:
            cursor.execute('''
                UPDATE users SET total_unlocks = COALESCE(total_unlocks, 0) + 1 WHERE id = %s
            ''', (user_id,))
            app.logger.info(f"✅ New unlock - incremented total_unlocks for user {user_id}")

        # Update daily unlock counter (FREE users only)
        if tier == 'free':
            from datetime import date
            today = date.today()
            cursor.execute('''
                UPDATE creators
                SET daily_unlocks_used = daily_unlocks_used + 1,
                    last_unlock_date = %s
                WHERE id = %s
            ''', (today, creator_id))
            app.logger.info(f"✅ Incremented quota for creator {creator_id} - new count will be {daily_unlocks + 1}")

        conn.commit()
        conn.close()

        return jsonify({
            'applicationUrl': brand['application_url'],
            'contactEmail': brand['pr_contact_email'],
            'prManagerName': brand['pr_manager_name'],
            'message': f"{brand['name']} saved to your pipeline"
        }), 200

    except Exception as e:
        app.logger.error(f"Error unlocking brand: {str(e)}")
        if 'conn' in locals():
            conn.rollback()
            conn.close()
        return jsonify({'error': str(e)}), 500


@app.route('/api/public/brands/<slug>/redirect', methods=['GET'])
def brand_application_redirect(slug):
    """Apply Now on a public brand page: send a signed-in creator to the brand's application form.

    Same rules as /unlock (5 free application forms a day, unlimited on Pro), but uses the session cookie,
    since this is a plain link. Signed out, over the limit, or no form on file: back to the brand page.
    """
    from datetime import date
    from urllib.parse import quote
    from services.polly_alerts import frontend_url

    page = f"{frontend_url()}/brand/{quote(slug)}"
    user_id = session.get('user_id')
    if not user_id:
        return redirect(f"{frontend_url()}/register/creator?redirect=/brand/{quote(slug)}", code=302)
    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        # Brand pages are pr_brands rows (the old `brands` table has no slug: every Apply click failed).
        cursor.execute(
            "SELECT id, application_form_url, website FROM pr_brands "
            "WHERE slug = %s AND COALESCE(status, 'published') = 'published'", (slug,))
        brand = cursor.fetchone() or {}
        target = next((u for u in (brand.get('application_form_url'), brand.get('website'))
                       if str(u or '').startswith(('https://', 'http://'))), None)
        if not brand or not target:
            return redirect(page, code=302)
        cursor.execute('SELECT id FROM creators WHERE user_id = %s', (user_id,))
        creator = cursor.fetchone()
        if not creator:
            return redirect(page, code=302)
        # Applying is unlimited; only unlocking contact details counts against the free quota (public_routes).
        cursor.execute(
            "INSERT INTO creator_pipeline (creator_id, brand_id, stage, created_at, updated_at) "
            "VALUES (%s, %s, 'saved', NOW(), NOW()) "
            "ON CONFLICT (creator_id, brand_id) DO UPDATE SET updated_at = NOW()",
            (creator['id'], brand['id']))
        conn.commit()
        return redirect(target, code=302)
    except Exception as e:
        app.logger.error(f"Brand application redirect failed for {slug}: {e}")
        if conn:
            conn.rollback()
        return redirect(page, code=302)
    finally:
        if conn:
            conn.close()


@app.route('/c/<username>', methods=['GET'])
def public_creator_profile(username):
    """
    Public creator profile endpoint for /c/{username} URLs
    Returns creator profile with projects if profile is public
    """
    try:
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        # Fetch creator info
        cursor.execute('''
            SELECT creators.id AS creator_id, creators.username, creators.bio, creators.followers_count,
                   creators.image_profile, creators.public_profile_enabled, creators.social_links,
                   users.first_name, users.last_name
            FROM creators
            JOIN users ON creators.user_id = users.id
            WHERE creators.username = %s
        ''', (username,))
        creator = cursor.fetchone()

        if not creator or not creator.get('public_profile_enabled'):
            cursor.close()
            conn.close()
            return jsonify({'error': 'Profile not found or not public'}), 404

        creator_id = creator['creator_id']

        # Parse social_links as JSON if present
        social_links = []
        if 'social_links' in creator and creator['social_links']:
            try:
                if isinstance(creator['social_links'], str):
                    social_links = json.loads(creator['social_links'])
                elif isinstance(creator['social_links'], list):
                    social_links = creator['social_links']
            except Exception:
                social_links = []

        # Fetch open sponsorship projects
        try:
            cursor.execute('''
                SELECT id, description, platforms, min_bid, status, snippet_url, audience_target,
                       topics, projected_views, content_format, currency
                FROM sponsor_drafts
                WHERE creator_id = %s AND status = 'Approved'
                ORDER BY created_at DESC
            ''', (creator_id,))
        except Exception as e:
            # If currency column doesn't exist, select without it
            if 'column "currency" does not exist' in str(e).lower():
                cursor.execute('''
                    SELECT id, description, platforms, min_bid, status, snippet_url, audience_target,
                           topics, projected_views, content_format
                    FROM sponsor_drafts
                    WHERE creator_id = %s AND status = 'Approved'
                    ORDER BY created_at DESC
                ''', (creator_id,))
            else:
                raise

        drafts = cursor.fetchall()

        # Format platform, audience_target, topics as lists for frontend
        for draft in drafts:
            try:
                if isinstance(draft['platforms'], str):
                    draft['platforms'] = json.loads(draft['platforms'])
                if 'audience_target' in draft:
                    if isinstance(draft['audience_target'], str):
                        try:
                            draft['audience_target'] = json.loads(draft['audience_target'])
                        except:
                            draft['audience_target'] = [draft['audience_target']]
                    elif not isinstance(draft['audience_target'], list):
                        draft['audience_target'] = [draft['audience_target']] if draft['audience_target'] else []
                if 'topics' in draft and isinstance(draft['topics'], str):
                    draft['topics'] = json.loads(draft['topics'])
                # Ensure currency is set (default to EUR if missing or NULL)
                if 'currency' not in draft or not draft['currency']:
                    draft['currency'] = 'EUR'
            except Exception:
                pass

        profile = {
            'id': creator_id,
            'username': creator['username'],
            'display_name': creator['username'],
            'bio': creator['bio'],
            'image_profile': creator['image_profile'],
            'followers_count': creator['followers_count'],
            'social_links': social_links,
            'projects': [
                {
                    'id': d['id'],
                    'title': d['description'],
                    'platforms': d['platforms'],
                    'starting_bid': d['min_bid'],
                    'status': d['status'],
                    'snippet_url': d.get('snippet_url'),
                    'audience_targets': d.get('audience_target'),
                    'topics': d.get('topics'),
                    'projected_views': d.get('projected_views'),
                    'content_format': d.get('content_format', 'Post'),
                    'currency': d.get('currency') or 'EUR'
                } for d in drafts
            ]
        }

        cursor.close()
        conn.close()
        return jsonify(profile), 200

    except Exception as e:
        app.logger.error(f"Error fetching public creator profile: {str(e)}")
        return jsonify({'error': str(e)}), 500


def send_welcome_email(user_id, user_role, user_data, template_type='WELCOME_CREATOR'):
    """
    Send a personalized welcome email to new users using dedicated template
    """
    try:
        app.logger.info(f"🎉 Starting welcome email for user_id={user_id}, role={user_role}, email={user_data.get('email')}")

        # Add creator's public profile URL for creators
        if user_role == 'creator' and user_data.get('username'):
            base_url = get_base_url()
            user_data['public_profile_url'] = f"{base_url}/c/{user_data['username']}"
            app.logger.info(f"🔗 Creator public profile URL: {user_data['public_profile_url']}")

        template_key = template_type
        template = NOTIFICATION_TEMPLATES.get(template_key, {}).get(user_role, {})

        if not template:
            app.logger.warning(f"No welcome template found for {user_role}")
            return False

        subject = template['subject'](user_data)
        message = template['message'](user_data)
        action_url = template['action_url'](user_data)
        action_text = template['action_text'](user_data)

        # Get secondary action data if available
        secondary_action_url = template.get('secondary_action_url', lambda data: None)(user_data)
        secondary_action_text = template.get('secondary_action_text', lambda data: None)(user_data)

        preheader = template.get('preheader', lambda data: None)(user_data) or 'Browse 500+ PR forms for brands with direct application links'

        app.logger.info(f"📧 Welcome email template loaded: subject='{subject}', action_url='{action_url}'")

        # V5 template (conversion_email.html) — clean white card, black CTA
        try:
            from email_cron_routes import send_template_email

            success, error = send_template_email(
                user_data['email'],
                'conversion_email.html',
                subject,
                {
                    'subject': subject,
                    'preheader': preheader,
                    'message': message,
                    'action_url': action_url,
                    'action_text': action_text,
                }
            )
            if success:
                app.logger.info(f"✅ Welcome email sent successfully to {user_data['email']} for {user_role}")
                return True

            app.logger.error(f"🔥 Failed to send welcome email to user {user_id}: {error}")

            # Fallback to legacy welcome template
            try:
                app.logger.info("🔄 Attempting fallback with welcome_email template")
                send_email(
                    to_email=user_data['email'],
                    message=message,
                    data=user_data,
                    action_url=action_url,
                    action_text=action_text,
                    user_id=user_id,
                    subject=subject,
                    template_name='welcome_email',
                    preheader=preheader,
                )
                app.logger.info(f"✅ Fallback welcome email sent successfully")
                return True
            except Exception as fallback_error:
                app.logger.error(f"🔥 Fallback email also failed: {str(fallback_error)}")
                return False

        except Exception as send_error:
            app.logger.error(f"🔥 Welcome email send error for user {user_id}: {str(send_error)}")
            return False

    except Exception as e:
        app.logger.error(f"🔥 Failed to send welcome email to user {user_id}: {str(e)}")
        return False


def send_email(to_email, message, data=None, action_url=None, action_text=None, user_id=None, subject=None, template_name=None, preheader=None, email_header_title=None, email_header_subtitle=None):
    try:
        smtp_server = os.getenv('SMTP_SERVER', 'smtp.gmail.com')
        smtp_port = int(os.getenv('SMTP_PORT', 587))
        smtp_username = os.getenv('SMTP_USERNAME')
        smtp_password = os.getenv('SMTP_PASSWORD')
        sender_name = os.getenv('EMAIL_SENDER_NAME', 'Newcollab team')


        env = Environment(loader=FileSystemLoader('templates'))
        # Use custom template if specified, otherwise use default
        if template_name:
            html_template = env.get_template(f'{template_name}.html')
            text_template = env.get_template(f'{template_name}.txt')
        else:
            html_template = env.get_template('email_template.html')
            text_template = env.get_template('email_template.txt')

        safe_message = escape(message)
        safe_data = {k: escape(str(v)) for k, v in (data or {}).items()}
        safe_action_url = action_url
        safe_action_text = escape(action_text) if action_text else None
        safe_user_id = escape(str(user_id)) if user_id else None
        safe_subject = escape(subject) if subject else f"Newcollab Notification"


        html_content = html_template.render(
            message=safe_message,
            data=safe_data,
            action_url=safe_action_url,
            action_text=safe_action_text,
            user_id=safe_user_id
        )
        text_content = text_template.render(
            message=safe_message,
            data=safe_data,
            action_url=safe_action_url,
            action_text=safe_action_text,
            user_id=safe_user_id
        )

        msg = MIMEMultipart('alternative')
        msg['From'] = f"{sender_name} <{smtp_username}>" 
        msg['To'] = to_email
        msg['Subject'] = safe_subject
        msg.attach(MIMEText(text_content, 'plain'))
        msg.attach(MIMEText(html_content, 'html'))

        server = smtplib.SMTP(smtp_server, smtp_port)
        server.starttls()
        server.login(smtp_username, smtp_password)
        server.sendmail(smtp_username, to_email, msg.as_string())
        server.quit()
        app.logger.info(f"Email sent to {to_email} with subject: {safe_subject}")
    except Exception as e:
        app.logger.error(f"🔥 Failed to send email to {to_email}: {str(e)}")
        raise

NOTIFICATION_TEMPLATES = {
    'CONTENT_SUBMITTED': {
        'creator': {
            'subject': lambda data: f"Content Submitted: {data['product_name']}",
            'message': lambda data: f"👍 Content Submitted! Your content for '{data['product_name']}' (Booking #{data['bNew Bid Received! ooking_id']}) has been submitted. Awaiting brand review.",
            'action_url': lambda data: f"https://newcollab.co/creator/dashboard/bookings#{data['booking_id']}",
            'action_text': lambda data: "View Submission"
        },
        'brand': {
            'subject': lambda data: f"Content from @{data['creator_username']}",
            'message': lambda data: f"🔔 New Content Submitted! @{data['creator_username']} has submitted content for '{data['product_name']}' (Booking #{data['booking_id']}). Please review.",
            'action_url': lambda data: f"https://newcollab.co/brand/dashboard/bookings#{data['booking_id']}",
            'action_text': lambda data: "Review Content"
        }
    },
    'CONTENT_APPROVED': {
        'creator': {
            'subject': lambda data: f"Content Approved: {data['product_name']}",
            'message': lambda data: f"🎉 Content Approved! Your content for '{data['product_name']}' (Booking #{data['booking_id']}) has been approved. Please publish it.",
            'action_url': lambda data: f"https://newcollab.co/creator/dashboard/bookings#{data['booking_id']}",
            'action_text': lambda data: "Publish Content"
        }
    },
    'CONTENT_APPROVED_CONFIRMATION': {
        'brand': {
            'subject': lambda data: f"Approved: @{data['creator_username']}'s Content",
            'message': lambda data: f"✅ Content Approved! You've approved content for '{data['product_name']}' by @{data['creator_username']} (Booking #{data['booking_id']}). Awaiting publication.",
            'action_url': lambda data: f"https://newcollab.co/brand/dashboard/bookings#{data['booking_id']}",
            'action_text': lambda data: "View Booking"
        }
    },
    'CONTENT_REVISION_REQUESTED': {
        'creator': {
            'subject': lambda data: f"Revise: {data['product_name']}",
            'message': lambda data: f"📝 Revision Requested! The brand has requested changes for '{data['product_name']}' (Booking #{data['booking_id']}). Feedback: {data['revision_notes']}",
            'action_url': lambda data: f"https://newcollab.co/creator/dashboard/bookings#{data['booking_id']}",
            'action_text': lambda data: "Revise Content"
        }
    },
    'Revision Requested': {  # Kept as alias for backward compatibility
        'creator': {
            'subject': lambda data: f"Revise Content for {data['product_name']}",
            'message': lambda data: f"🔄 Revision Requested: The brand has requested changes for '{data['product_name']}'. Feedback: {data['revision_notes']}",
            'action_url': lambda data: f"https://newcollab.co/creator/dashboard/bookings#{data['booking_id']}",
            'action_text': lambda data: "View Feedback"
        }
    },
    'Bid Submitted': {
        'creator': {
            'subject': lambda data: f"New Bid from {data['brand_name']}",
            'message': lambda data: f"💸 New Bid Received! {data['brand_name']} has submitted a bid of €{data['bid_amount']} for Draft #{data['draft_id']}. Message: {data['pitch']}",
            'action_url': lambda data: f"https://newcollab.co/creator/dashboard/campaign-invites#{data['draft_id']}",
            'action_text': lambda data: "Review Bid"
        }
    },
    'NEW_BOOKING': {
        'creator': {
            'subject': lambda data: f"New Booking: {data['product_name']}",
            'message': lambda data: f"🎉 New Booking Received! Create content for '{data['product_name']}' (Booking #{data['booking_id']}).",
            'action_url': lambda data: f"https://newcollab.co/creator/dashboard/bookings#{data['booking_id']}",
            'action_text': lambda data: "View Booking"
        },
        'brand': {
            'subject': lambda data: f"Booking Created: {data['product_name']}",
            'message': lambda data: f"✅ Your booking for '{data['product_name']}' (Booking #{data['booking_id']}) has been created. Awaiting creator's content.",
            'action_url': lambda data: f"https://newcollab.co/brand/dashboard/bookings#{data['booking_id']}",
            'action_text': lambda data: "View Booking"
        }
    },
    'BOOKING_STEP_UPDATE': {
        'creator': {
            'subject': lambda data: f"Booking #{data['booking_id']} Update",
            'message': lambda data: f"📢 Booking Update! Your booking #{data['booking_id']} for '{data['product_name']}' is now '{data['status']}'.",
            'action_url': lambda data: f"https://newcollab.co/creator/dashboard/bookings#{data['booking_id']}",
            'action_text': lambda data: "Check Status"
        },
        'brand': {
            'subject': lambda data: f"Booking #{data['booking_id']} Update",
            'message': lambda data: f"📢 Booking Update! Booking #{data['booking_id']} for '{data['product_name']}' is now '{data['status']}'.",
            'action_url': lambda data: f"https://newcollab.co/brand/dashboard/bookings#{data['booking_id']}",
            'action_text': lambda data: "Check Status"
        }
    },
    'BID_ACCEPTED': {
        'brand': {
            'subject': lambda data: f"Bid Accepted by @{data['creator_username']}",
            'message': lambda data: f"🎉 Bid Accepted! Your €{data['bid_amount']} bid for draft #{data['draft_id']} was accepted by @{data['creator_username']}.",
            'action_url': lambda data: f"https://newcollab.co/brand/dashboard/bookings#{data['booking_id']}",
            'action_text': lambda data: "View Booking"
        }
    },
    'PAYMENT_COMPLETED': {
        'creator': {
            'subject': lambda data: f"Payment of €{data['amount']} Received",
            'message': lambda data: f"💸 Payment Received! Payment of €{data['amount']} for booking #{data['booking_id']} has been received!",
            'action_url': lambda data: f"https://newcollab.co/creator/dashboard/payments#{data['booking_id']}",
            'action_text': lambda data: "View Payment"
        },
        'brand': {
            'subject': lambda data: f"Payment of €{data['amount']} Completed",
            'message': lambda data: f"✅ Payment Completed! Payment of €{data['amount']} for booking #{data['booking_id']} has been completed.",
            'action_url': lambda data: f"https://newcollab.co/brand/dashboard/bookings#{data['booking_id']}",
            'action_text': lambda data: "View Booking"
        }
    },
    'NEW_MESSAGE': {
        'creator': {
            'subject': lambda data: f"Message from {data['sender_name']}",
            'message': lambda data: f"📩 New Message! You have a new message from {data['sender_name']} about booking #{data['booking_id']}: {data['message_text']}",
            'action_url': lambda data: f"https://newcollab.co/creator/dashboard/bookings#{data['booking_id']}/messages",
            'action_text': lambda data: "Reply Now"
        },
        'brand': {
            'subject': lambda data: f"Message from {data['sender_name']}",
            'message': lambda data: f"📩 New Message! You have a new message from {data['sender_name']} about booking #{data['booking_id']}: {data['message_text']}",
            'action_url': lambda data: f"https://newcollab.co/brand/dashboard/bookings#{data['booking_id']}/messages",
            'action_text': lambda data: "Reply Now"
        }
    },
    'SUBSCRIPTION_INITIATED': {
        'brand': {
            'subject': lambda data: f"Subscribed to {data['package_name']}",
            'message': lambda data: f"✅ Subscription Initiated! You have initiated a subscription to '{data['package_name']}' by @{data['creator_username']} (Subscription #{data['subscription_id']}).",
            'action_url': lambda data: f"https://newcollab.co/brand/dashboard/bookings#{data['subscription_id']}",
            'action_text': lambda data: "View Subscription"
        },
        'creator': {
            'subject': lambda data: f"New Subscription: {data['package_name']}",
            'message': lambda data: f"🎉 Subscription Received! {data['brand_name']} has subscribed to your package '{data['package_name']}' (Subscription #{data['subscription_id']}).",
            'action_url': lambda data: f"https://newcollab.co/creator/dashboard/my-offers#{data['subscription_id']}",
            'action_text': lambda data: "View Subscription"
        }
    },
    'DELIVERABLES_APPROVED': {
        'brand': {
            'subject': lambda data: f"Approved: {data['package_name']}",
            'message': lambda data: f"✅ Deliverables Approved! You have approved deliverables for '{data['package_name']}' by @{data['creator_username']} (Subscription #{data['subscription_id']}). Payment of €{data['amount']} released.",
            'action_url': lambda data: f"https://newcollab.co/brand/dashboard/bookings#{data['subscription_id']}",
            'action_text': lambda data: "View Subscription"
        },
        'creator': {
            'subject': lambda data: f"€{data['amount']} Paid for {data['package_name']}",
            'message': lambda data: f"💸 Payment Received! Payment of €{data['amount']} for '{data['package_name']}' (Subscription #{data['subscription_id']}) has been released by {data['brand_name']}.",
            'action_url': lambda data: f"https://newcollab.co/creator/dashboard/payments#{data['subscription_id']}",
            'action_text': lambda data: "View Payment"
        }
    },
    'NEW_CAMPAIGN_INVITE': {
        'creator': {
            'subject': lambda data: f"Campaign Invite: {data['product_name']}",
            'message': lambda data: f"📩 New Campaign Invite! You have received a new campaign invite for '{data['product_name']}' from {data['brand_name']}. Bid: €{data['bid_amount']}. Please review and accept or reject the invite.",
            'action_url': lambda data: f"https://newcollab.co/creator/dashboard/campaign-invites#{data['booking_id']}",
            'action_text': lambda data: "Review Invite"
        },
        'brand': {
            'subject': lambda data: f"Invite Sent: {data['product_name']}",
            'message': lambda data: f"📩 Campaign Invite Sent! Your campaign invite for '{data['product_name']}' has been sent to the creator. Awaiting response.",
            'action_url': lambda data: f"https://newcollab.co/brand/dashboard/bookings#{data['booking_id']}",
            'action_text': lambda data: "View Invite"
        }
    },
    'CAMPAIGN_INVITE_ACCEPTED': {
        'creator': {
            'subject': lambda data: f"Accepted: {data['brand_name']}'s Invite",
            'message': lambda data: f"🎉 Campaign Invite Accepted! You have accepted the campaign invite from {data['brand_name']} for Booking #{data['booking_id']}.",
            'action_url': lambda data: f"https://newcollab.co/creator/dashboard/bookings#{data['booking_id']}",
            'action_text': lambda data: "View Booking"
        },
        'brand': {
            'subject': lambda data: f"Invite Accepted: {data['product_name']}",
            'message': lambda data: f"✅ Campaign Invite Accepted! Your campaign invite for '{data['product_name']}' has been accepted by the creator for Booking #{data['booking_id']}.",
            'action_url': lambda data: f"https://newcollab.co/brand/dashboard/bookings#{data['booking_id']}",
            'action_text': lambda data: "View Booking"
        }
    },
    'CAMPAIGN_INVITE_REJECTED': {
        'creator': {
            'subject': lambda data: f"Rejected: {data['brand_name']}'s Invite",
            'message': lambda data: f"You have rejected the campaign invite from {data['brand_name']} for Booking #{data['booking_id']}.",
            'action_url': lambda data: f"https://newcollab.co/creator/dashboard/campaign-invites#{data['booking_id']}",
            'action_text': lambda data: "View Booking"
        },
        'brand': {
            'subject': lambda data: f"Invite Rejected: {data['product_name']}",
            'message': lambda data: f"Your campaign invite for '{data['product_name']}' has been rejected by the creator for Booking #{data['booking_id']}.",
            'action_url': lambda data: f"https://newcollab.co/brand/dashboard/bookings#{data['booking_id']}",
            'action_text': lambda data: "View Booking"
        }
    },
    'WELCOME_CREATOR': {
        'creator': {
            'subject': lambda data: f"Welcome to Newcollab, {data.get('first_name', '')}!",
            'message': lambda data: (
                f"<p>Hi {data.get('first_name', 'there')},</p>"
                f"<p>Welcome to Newcollab — you're in.</p>"
                f"<p>Browse <strong>500+ brands</strong> that accept PR applications, see which ones fit your niche, "
                f"and unlock contacts when you're ready to reach out.</p>"
                f"<p><strong>Your free plan includes:</strong></p>"
                f"<ul style='margin:0 0 16px;padding-left:20px;line-height:1.7;'>"
                f"<li>3 brand unlocks per month (strategy + contacts)</li>"
                f"<li>3 free applications to open opportunities</li>"
                f"<li>Match scores and reply-rate insights</li>"
                f"</ul>"
                f"<p>Creators who apply consistently usually land their first PR package within 2 weeks. "
                f"Start with one brand that fits — we'll handle the rest.</p>"
            ),
            'preheader': lambda data: '3 free unlocks + 500+ PR brands waiting for you',
            'action_url': lambda data: f"{get_base_url()}/creator/dashboard/pr-brands",
            'action_text': lambda data: "Browse brands",
            'secondary_action_url': lambda data: None,
            'secondary_action_text': lambda data: None
        },
        'brand': {
            'subject': lambda data: f"Welcome to Newcollab, {data.get('first_name', '')}!",
            'message': lambda data: f"<h2>Welcome to Newcollab, {data.get('first_name', '')}! 🎉</h2><p>You're all set to start discovering talented creators for your brand collaborations.</p><p>Browse our creator marketplace to find the perfect match for your campaigns!</p>",
            'action_url': lambda data: f"{get_base_url()}/brand/dashboard",
            'action_text': lambda data: "Go to Dashboard",
            'secondary_action_url': lambda data: f"{get_base_url()}/marketplace",
            'secondary_action_text': lambda data: "Browse Creators"
        }
    }
}

@app.route('/notifications', methods=['GET'])
def get_notifications():
    try:
        user_id = request.args.get('user_id')
        user_role = request.args.get('user_role')
        
        if not user_id or not user_role:
            app.logger.error("Missing user_id or user_role in query parameters")
            return jsonify({'error': 'user_id and user_role are required'}), 400

        if user_role != session.get('user_role') or str(user_id) != str(session.get('user_id')):
            app.logger.error(f"Unauthorized access: user_id={user_id}, user_role={user_role}, session={sorted(session.keys())}")
            return jsonify({'error': 'Unauthorized'}), 403

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        cursor.execute(
            '''
            SELECT id, user_id, user_role, event_type, message, is_read, created_at, data
            FROM notifications
            WHERE user_id = %s AND user_role = %s
            ORDER BY created_at DESC
            ''',
            (user_id, user_role)
        )
        notifications = cursor.fetchall()
        conn.close()
        return jsonify(notifications), 200
    except Exception as e:
        app.logger.error(f"Error fetching notifications: {str(e)}")
        return jsonify({'error': str(e)}), 500

@app.route('/notifications/<int:notification_id>/read', methods=['PUT'])
def mark_notification_read(notification_id):
    try:
        user_id = session.get('user_id')
        user_role = session.get('user_role')
        
        if not user_id or not user_role:
            app.logger.error("No user_id or user_role in session")
            return jsonify({'error': 'Unauthorized'}), 403

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        cursor.execute(
            '''
            SELECT user_id
            FROM notifications
            WHERE id = %s AND user_role = %s
            ''',
            (notification_id, user_role)
        )
        notification = cursor.fetchone()
        if not notification:
            conn.close()
            app.logger.error(f"Notification {notification_id} not found for user_role={user_role}")
            return jsonify({'error': 'Notification not found'}), 404

        if str(notification['user_id']) != str(user_id):
            conn.close()
            app.logger.error(f"Unauthorized: notification user_id={notification['user_id']} does not match session user_id={user_id}")
            return jsonify({'error': 'Unauthorized'}), 403

        cursor.execute(
            '''
            UPDATE notifications
            SET is_read = TRUE
            WHERE id = %s
            RETURNING id
            ''',
            (notification_id,)
        )
        result = cursor.fetchone()
        conn.commit()
        conn.close()

        if not result:
            app.logger.error(f"Failed to mark notification {notification_id} as read")
            return jsonify({'error': 'Failed to update notification'}), 500

        return jsonify({'message': 'Notification marked as read'}), 200
    except Exception as e:
        app.logger.error(f"Error marking notification read: {str(e)}")
        return jsonify({'error': str(e)}), 500


@app.route('/creators/me/stats', methods=['GET'])
def get_creator_stats():
    creator_id = session.get('creator_id')
    if not creator_id:
        app.logger.error("Unauthorized: No creator_id in session")
        return jsonify({"error": "Unauthorized"}), 403
    
    try:
        conn = get_db_connection()
        if not conn:
            app.logger.error("Database connection failed")
            return jsonify({'error': 'Database connection failed'}), 500
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        # Total Earnings: Sum of bid_amount minus platform_fee for Sponsor and Campaign Invite
        cursor.execute('''
            SELECT COALESCE(SUM(
                COALESCE(b.bid_amount, 0) - 
                COALESCE(b.platform_fee, 0)
            ), 0) AS total_earnings
            FROM bookings b
            WHERE b.creator_id = %s 
            AND b.type IN ('Sponsor', 'Campaign Invite')
            AND b.payment_status IN ('Completed', 'Paid', 'On Hold', 'Pending')
        ''', (creator_id,))
        total_earnings = cursor.fetchone()['total_earnings'] or 0.0

        # Active Campaigns: Count of active Sponsor and Campaign Invite bookings
        cursor.execute('''
            SELECT COUNT(*) AS active_campaigns
            FROM bookings b
            WHERE b.creator_id = %s 
            AND b.type IN ('Sponsor', 'Campaign Invite')
            AND b.payment_status IN ('On Hold', 'Pending')
        ''', (creator_id,))
        active_campaigns = cursor.fetchone()['active_campaigns'] or 0

        # Pending Actions: Count of bookings awaiting creator action
        cursor.execute('''
            SELECT COUNT(*) AS pending_actions
            FROM bookings b
            WHERE b.creator_id = %s 
            AND b.type IN ('Sponsor', 'Campaign Invite')
            AND b.content_status IN ('Confirmed', 'Pending', 'Revision Requested', 'Approved')
        ''', (creator_id,))
        pending_actions = cursor.fetchone()['pending_actions'] or 0

        stats = {
            "total_earnings": float(total_earnings),
            "active_campaigns": active_campaigns,
            "pending_actions": pending_actions
        }

        app.logger.info(f"🟢 Stats fetched for creator_id={creator_id}: {stats}")
        return jsonify(stats), 200
    except Exception as e:
        app.logger.error(f"Error fetching creator stats: {str(e)}")
        return jsonify({"error": str(e)}), 500
    finally:
        if 'conn' in locals() and not conn.closed:
            conn.close()


@app.route('/creator-recent-requests', methods=['GET'])
def get_creator_recent_requests():
    creator_id = 1  # Example: session.get('creator_id', 1)
    try:
        requests_data = query_to_fetch_recent_requests(creator_id)
        if requests_data:
            return jsonify(requests_data)
        else:
            return jsonify({'error': 'No recent requests found for this creator'}), 404
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/creator-submission-metrics', methods=['GET'])
def get_submission_metrics():
    creator_id = 1  # For testing, replace with actual logged-in creator's ID
    metrics_data = query_to_fetch_submission_metrics(creator_id)
    return jsonify(metrics_data)

@app.route('/collaboration-requests', methods=['GET'])
def collaboration_requests():
    conn = None
    cursor = None  # Initialize cursor to None

    try:
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        
        # Fetch collaboration requests (messages table doesn't have request_id - hardcode unread to 0)
        cursor.execute('''
            SELECT cr.*, 0 AS unread_count
            FROM collaboration_requests cr
            ORDER BY cr.created_at DESC
        ''')
        requests = cursor.fetchall()
        
        # Return the fetched data
        return jsonify(requests), 200
        
    except Exception as e:
        app.logger.error(f"Error in collaboration_requests: {e}")
        return jsonify({'error': str(e)}), 500

    finally:
        if cursor:
            cursor.close()
        if conn:
            conn.close()

@app.route('/creators/<int:creator_id>/bookings', methods=['GET', 'OPTIONS'])
def get_creator_bookings(creator_id):
    if request.method == 'OPTIONS':
        response = jsonify({"message": "CORS preflight successful"})
        response.headers['Access-Control-Allow-Origin'] = 'http://localhost:3000'
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        response.headers['Access-Control-Allow-Methods'] = 'GET, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
        return response, 200

    try:
        session_creator_id = session.get('creator_id')
        if not session_creator_id or session_creator_id != creator_id:
            app.logger.error(f"Unauthorized: Creator {creator_id} not logged in")
            return jsonify({"error": "Unauthorized: Must be logged in as the creator"}), 403

        conn = get_db_connection()
        if not conn:
            app.logger.error("Database connection failed")
            return jsonify({'error': 'Database connection failed'}), 500
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        cursor.execute(
            '''
            SELECT 
                b.id, b.brand_id, b.product_name, b.product_link, b.brief, b.bid_amount,
                b.promotion_date, b.free_sample, b.status, b.type, b.created_at, b.updated_at,
                b.content_link, b.content_file_url, b.submission_notes, b.revision_notes,
                b.payment_status, br.name AS brand_name
            FROM bookings b
            LEFT JOIN brands br ON b.brand_id = br.id
            WHERE b.creator_id = %s
            ORDER BY b.created_at DESC
            ''',
            (creator_id,)
        )
        bookings = cursor.fetchall()

        conn.close()
        app.logger.info(f"Fetched {len(bookings)} bookings for creator {creator_id}")
        return jsonify(bookings), 200

    except Exception as e:
        app.logger.error(f"Error fetching bookings for creator {creator_id}: {str(e)}")
        return jsonify({"error": str(e)}), 500

@app.route('/creators/<int:creator_id>/campaign-invites', methods=['GET'])
def get_campaign_invites(creator_id):
    try:
        user_role = session.get('user_role')
        session_creator_id = session.get('creator_id')
        app.logger.debug(f"Session data: {sorted(session.keys())}")

        if not user_role or user_role != 'creator':
            app.logger.error(f"Unauthorized access to campaign invites: user_role={user_role}")
            return jsonify({"error": "Unauthorized: Must be logged in as a creator"}), 403

        if not session_creator_id or session_creator_id != creator_id:
            app.logger.error(f"Unauthorized: creator_id={creator_id} does not match session_creator_id={session_creator_id}")
            return jsonify({"error": "Unauthorized: Creator ID mismatch"}), 403

        status = request.args.get('status', 'Invited')
        valid_statuses = ['Invited', 'Accepted', 'Rejected']
        if status not in valid_statuses:
            app.logger.error(f"Invalid status: {status}. Valid options: {valid_statuses}")
            return jsonify({"error": f"Invalid status. Valid options: {', '.join(valid_statuses)}"}), 400

        conn = get_db_connection()
        if not conn:
            app.logger.error("Database connection failed")
            return jsonify({'error': 'Database connection failed'}), 500
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        query = '''
           SELECT 
                b.id, 
                b.brand_id, 
                b.product_name, 
                b.product_link, 
                b.brief, 
                b.bid_amount,
                b.promotion_date, 
                b.is_gifting, 
                b.status, 
                b.type, 
                b.created_at, 
                b.updated_at,
                b.platforms,  -- Add this line
                COALESCE(br.name, 'Unknown Brand') AS brand_name,
                br.logo AS brand_logo
            FROM bookings b
            LEFT JOIN brands br ON b.brand_id = br.id
            WHERE b.creator_id = %s 
            AND LOWER(b.type) = LOWER('Campaign Invite') 
            AND LOWER(b.status) = LOWER(%s)
            ORDER BY b.created_at DESC
        '''
        params = [creator_id, status]

        app.logger.debug(f"Executing campaign invites query: {query} with params: {params}")
        cursor.execute(query, params)
        invites = cursor.fetchall()
        app.logger.debug(f"Fetched invites: {len(invites)} items: {invites}")

        conn.close()
        app.logger.info(f"Campaign invites response: {len(invites)} items fetched for creator_id={creator_id}, status={status}")
        return jsonify(invites), 200

    except Exception as e:
        app.logger.error(f"Error fetching campaign invites for creator_id={creator_id}: {str(e)}")
        if 'conn' in locals() and not conn.closed:
            conn.close()
        return jsonify({"error": str(e)}), 500

import json

@app.route('/create-campaign-invite', methods=['POST'])
def create_campaign_invite():
    try:
        user_role = session.get('user_role')
        brand_id = session.get('brand_id')
        data = request.get_json()
        app.logger.debug(f"Received campaign invite data: {data}")

        if user_role != 'brand':
            app.logger.error(f"Unauthorized access: user_role={user_role}")
            return jsonify({"error": "Unauthorized: Must be a brand"}), 403

        if not brand_id:
            app.logger.error("No brand_id in session")
            return jsonify({"error": "Brand ID not found in session"}), 403

        required_fields = ['creator_id', 'product_name', 'product_link', 'brief', 'promotion_date', 'bid_amount', 'platforms']
        for field in required_fields:
            if field not in data or data[field] is None or (field == 'platforms' and not data[field]):
                app.logger.error(f"Missing or invalid required field: {field}")
                return jsonify({"error": f"Missing or invalid required field: {field}"}), 400

        conn = get_db_connection()
        if not conn:
            app.logger.error("Database connection failed")
            return jsonify({'error': 'Database connection failed'}), 500
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        # Validate creator_id
        cursor.execute('SELECT id FROM creators WHERE id = %s', (data['creator_id'],))
        creator = cursor.fetchone()
        if not creator:
            app.logger.error(f"Creator not found: creator_id={data['creator_id']}")
            return jsonify({"error": "Creator not found"}), 404

        # Validate platforms
        valid_platforms = [
            'Instagram', 'TikTok', 'YouTube', 'Facebook', 'Twitter', 
            'LinkedIn', 'Snapchat', 'Pinterest', 'Twitch'
        ]
        invalid_platforms = [p for p in data['platforms'] if p not in valid_platforms]
        if invalid_platforms:
            app.logger.error(f"Invalid platforms: {invalid_platforms}")
            return jsonify({"error": f"Invalid platforms: {invalid_platforms}"}), 400

        # Insert booking
        cursor.execute(
            '''
            INSERT INTO bookings (
                creator_id, brand_id, product_name, product_link, brief, promotion_date,
                is_gifting, bid_amount, type, status, content_status, payment_status,
                payment_method, created_at, updated_at, platforms
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW(), NOW(), %s)
            RETURNING id, creator_id, brand_id, product_name, type, status, is_gifting, platforms
            ''',
            (
                data['creator_id'],
                brand_id,
                data['product_name'],
                data['product_link'],
                data['brief'],
                data['promotion_date'],
                data.get('is_gifting', False),
                data['bid_amount'],
                'Campaign Invite',
                'Invited',
                'Pending',
                'On Hold',
                'stripe',  # Default, adjust if needed
                json.dumps(data['platforms'])
            )
        )
        booking = cursor.fetchone()
        if not booking:
            app.logger.error("Failed to create booking")
            return jsonify({"error": "Failed to create booking"}), 500

        # Fetch creator and brand details for notifications
        cursor.execute('SELECT user_id FROM creators WHERE id = %s', (data['creator_id'],))
        creator = cursor.fetchone()
        cursor.execute('SELECT user_id, name FROM brands WHERE id = %s', (brand_id,))
        brand = cursor.fetchone()

        notification_data = {
            'booking_id': booking['id'],
            'product_name': booking['product_name'],
            'brand_name': brand['name'],
            'action': 'New campaign invite received'
        }
        create_notification(
            user_id=creator['user_id'],
            user_role='creator',
            event_type='NEW_CAMPAIGN_INVITE',
            data=notification_data,
            should_send_email=True,
            parent_conn=conn
        )
        create_notification(
            user_id=brand['user_id'],
            user_role='brand',
            event_type='CAMPAIGN_INVITE_SENT',
            data={**notification_data, 'action': 'Campaign invite sent to creator'},
            should_send_email=True,
            parent_conn=conn
        )

        conn.commit()
        app.logger.info(f"Campaign invite created: booking_id={booking['id']}, creator_id={data['creator_id']}, brand_id={brand_id}")
        return jsonify({
            "message": "Campaign invite created successfully",
            "booking_id": booking['id']
        }), 201

    except Exception as e:
        app.logger.error(f"Error creating campaign invite: {str(e)}")
        if 'conn' in locals():
            try:
                conn.rollback()
            except Exception as rollback_e:
                app.logger.error(f"Rollback failed: {str(rollback_e)}")
        if 'conn' in locals() and not conn.closed:
            conn.close()
        return jsonify({"error": str(e)}), 500

@app.route('/bookings/<int:booking_id>/accept', methods=['POST'])
def accept_booking(booking_id):
    app.logger.info(f"Starting accept_booking for booking_id: {booking_id}")
    try:
        user_role = session.get('user_role')
        creator_id = session.get('creator_id')
        app.logger.debug(f"Session data: {sorted(session.keys())}")

        if user_role != 'creator':
            app.logger.error(f"Unauthorized: user_role={user_role} cannot accept booking")
            return jsonify({"error": "Unauthorized: Must be a creator"}), 403

        conn = get_db_connection()
        if not conn:
            app.logger.error("Database connection failed")
            return jsonify({"error": "Database connection failed"}), 500
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        app.logger.debug(f"Querying booking {booking_id}")
        cursor.execute(
            '''
            SELECT id, creator_id, brand_id, status, type, product_name, content_status
            FROM bookings 
            WHERE id = %s
            ''',
            (booking_id,)
        )
        booking = cursor.fetchone()
        if not booking:
            app.logger.error(f"Booking {booking_id} not found")
            cursor.close()
            conn.close()
            return jsonify({"error": "Booking not found"}), 404
        if booking['creator_id'] != creator_id:
            app.logger.error(f"Creator {creator_id} not authorized for booking {booking_id}")
            cursor.close()
            conn.close()
            return jsonify({"error": "Unauthorized: Not your booking"}), 403
        if booking['status'] != 'Invited':
            app.logger.error(f"Booking {booking_id} status is {booking['status']}, cannot accept")
            cursor.close()
            conn.close()
            return jsonify({"error": f"Booking is already {booking['status']}"}), 400
        if booking['type'] != 'Campaign Invite':
            app.logger.error(f"Booking {booking_id} type is {booking['type']}, not a campaign invite")
            cursor.close()
            conn.close()
            return jsonify({"error": "Booking is not a campaign invite"}), 400

        app.logger.debug(f"Updating booking {booking_id} to Confirmed")
        cursor.execute(
            '''
            UPDATE bookings 
            SET status = %s, content_status = %s, type = %s, updated_at = NOW()
            WHERE id = %s
            RETURNING id, status, content_status, type, updated_at
            ''',
            ('Confirmed', 'Confirmed', 'Sponsor', booking_id)
        )
        updated_booking = cursor.fetchone()
        if not updated_booking:
            app.logger.error(f"Failed to update booking {booking_id}")
            cursor.close()
            conn.close()
            return jsonify({"error": "Failed to accept booking"}), 500

        app.logger.debug(f"Fetching creator and brand details for notifications")
        cursor.execute('SELECT user_id FROM creators WHERE id = %s', (creator_id,))
        creator = cursor.fetchone()
        cursor.execute('SELECT user_id, name FROM brands WHERE id = %s', (booking['brand_id'],))
        brand = cursor.fetchone()

        if creator and brand:
            app.logger.debug(f"Creating notifications for booking {booking_id}")
            notification_data = {
                'booking_id': booking_id,
                'product_name': booking['product_name'],
                'brand_name': brand['name'],
                'action': 'Booking confirmed, please proceed with content creation'
            }
            create_notification(
                user_id=creator['user_id'],
                user_role='creator',
                event_type='CAMPAIGN_INVITE_ACCEPTED',
                data=notification_data,
                should_send_email=True,
                parent_conn=conn
            )
            notification_data['action'] = 'Creator has accepted your campaign invite'
            create_notification(
                user_id=brand['user_id'],
                user_role='brand',
                event_type='CAMPAIGN_INVITE_ACCEPTED',
                data=notification_data,
                should_send_email=True,
                parent_conn=conn
            )

        conn.commit()
        app.logger.info(f"Booking {booking_id} accepted by creator {creator_id}, status='Confirmed', content_status='Confirmed', type='Sponsor'")
        cursor.close()
        conn.close()
        return jsonify({
            "message": "Booking accepted successfully",
            "booking_id": updated_booking['id'],
            "status": updated_booking['status'],
            "content_status": updated_booking['content_status'],
            "type": updated_booking['type'],
            "updated_at": updated_booking['updated_at'].isoformat()
        }), 200

    except Exception as e:
        app.logger.error(f"Error accepting booking {booking_id}: {str(e)}")
        if 'conn' in locals():
            try:
                conn.rollback()
            except Exception as rollback_e:
                app.logger.error(f"Rollback failed: {str(rollback_e)}")
        if 'conn' in locals() and not conn.closed:
            conn.close()
        return jsonify({"error": str(e)}), 500


@app.route('/bookings/<int:booking_id>/reject', methods=['POST', 'OPTIONS'])
def reject_campaign_invite(booking_id):
    if request.method == 'OPTIONS':
        response = jsonify({"message": "CORS preflight successful"})
        response.headers['Access-Control-Allow-Origin'] = 'http://localhost:3000'
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        response.headers['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
        return response, 200

    try:
        creator_id = session.get('creator_id')
        if not creator_id:
            app.logger.error("Unauthorized: No creator_id in session")
            return jsonify({"error": "Unauthorized: Must be logged in as a creator"}), 403

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        # Verify booking exists and belongs to the creator
        cursor.execute(
            'SELECT id, creator_id, brand_id, status, type FROM bookings WHERE id = %s AND creator_id = %s',
            (booking_id, creator_id)
        )
        booking = cursor.fetchone()
        if not booking:
            conn.close()
            app.logger.error(f"Booking {booking_id} not found or not owned by creator {creator_id}")
            return jsonify({"error": "Booking not found or unauthorized"}), 404

        if booking['type'] != 'Campaign Invite':
            conn.close()
            app.logger.error(f"Booking {booking_id} is not a campaign invite")
            return jsonify({"error": "Booking is not a campaign invite"}), 400

        if booking['status'] != 'Invited':
            conn.close()
            app.logger.error(f"Booking {booking_id} is not in Invited status: {booking['status']}")
            return jsonify({"error": f"Booking is not in Invited status (current: {booking['status']})"}), 400

        # Update booking status
        cursor.execute(
            '''
            UPDATE bookings
            SET status = %s, updated_at = NOW()
            WHERE id = %s
            RETURNING id, status
            ''',
            ('Rejected', booking_id)
        )
        updated_booking = cursor.fetchone()

        # Notify brand and creator
        cursor.execute('SELECT user_id, name FROM brands WHERE id = %s', (booking['brand_id'],))
        brand = cursor.fetchone()
        cursor.execute('SELECT user_id FROM creators WHERE id = %s', (creator_id,))
        creator = cursor.fetchone()

        if brand and creator:
            notification_data = {
                'booking_id': booking_id,
                'brand_name': brand['name']
            }
            create_notification(
                user_id=brand['user_id'],
                user_role='brand',
                event_type='CAMPAIGN_INVITE_REJECTED',
                data={**notification_data, 'action': 'Creator has rejected your campaign invite'},
                should_send_email=True
            )
            create_notification(
                user_id=creator['user_id'],
                user_role='creator',
                event_type='CAMPAIGN_INVITE_REJECTED',
                data={**notification_data, 'action': 'You have rejected the campaign invite'},
                should_send_email=True
            )

        conn.commit()
        app.logger.info(f"Campaign invite rejected: booking_id={booking_id}")
        return jsonify({
            "message": "Campaign invite rejected successfully",
            "booking_id": updated_booking['id'],
            "status": updated_booking['status']
        }), 200

    except Exception as e:
        app.logger.error(f"Error rejecting campaign invite: {str(e)}")
        if 'conn' in locals():
            conn.rollback()
        return jsonify({"error": str(e)}), 500

    finally:
        if 'cursor' in locals():
            cursor.close()
        if 'conn' in locals() and not conn.closed:
            conn.close()

@app.route('/submit-collaboration-request', methods=['POST'])
def submit_collaboration_request():
    data = request.json
    creator_id = data.get('creator_id')
    brand_id = data.get('brand_id')
    product_name = data.get('product_name')
    content_brief = data.get('content_brief')
    commercial_model = data.get('commercial_model')
    commission_percentage = data.get('commission_percentage')
    fixed_fee = data.get('fixed_fee')
    previous_collaborations = data.get('previous_collaborations')
    status = data.get('status', 'pending')

    # Attempt to fetch creator statistics from the database
    try:
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        
        # Fetch the creator’s statistics from the creators table
        cursor.execute('''
            SELECT followers_count, top_locations, primary_age_range, niche AS platform_niche
            FROM creators
            WHERE id = %s
        ''', (creator_id,))
        creator_info = cursor.fetchone()

        # Assign creator statistics if not provided in the request
        statistics = {
            'follower_count': data.get('follower_count') or creator_info.get('followers_count'),
            'top_locations': data.get('top_locations') or creator_info.get('top_locations'),
            'primary_age_range': data.get('primary_age_range') or creator_info.get('primary_age_range'),
            'platform_niche': data.get('platform_niche') or creator_info.get('platform_niche')
        }

        # Convert statistics to JSON string
        statistics_json = json.dumps(statistics)

        # Insert collaboration request data into the database
        cursor.execute('''
            INSERT INTO collaboration_requests 
            (creator_id, brand_id, product_name, content_brief, statistics, commercial_model, 
             commission_percentage, fixed_fee, previous_collaborations, status)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ''', (creator_id, brand_id, product_name, content_brief, statistics_json, commercial_model, 
              commission_percentage, fixed_fee, previous_collaborations, status))
        
        conn.commit()
        return jsonify({'message': 'Collaboration request submitted successfully!'}), 201

    except Exception as e:
        app.logger.error(f"Error submitting collaboration request: {e}")
        return jsonify({'error': str(e)}), 500

    finally:
        if cursor:
            cursor.close()
        if conn:
            conn.close()



@app.route('/campaigns/<int:campaign_id>/applicants', methods=['GET'])
def get_campaign_applicants(campaign_id):
    try:
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        # Retrieve applicants for the specific campaign
        cursor.execute('''
            SELECT cr.creator_id, cr.content_brief, c.username, c.image_profile
            FROM collaboration_requests cr
            JOIN creators c ON cr.creator_id = c.id
            WHERE cr.brand_id = %s
        ''', (campaign_id,))
        applicants = cursor.fetchall()

        return jsonify(applicants), 200
    except Exception as e:
        app.logger.error(f"Error fetching applicants: {e}")
        return jsonify({'error': 'Failed to fetch applicants'}), 500
    finally:
        if cursor:
            cursor.close()
        if conn:
            conn.close()

@app.route('/creator-submission-history', methods=['GET'])
def creator_submission_history():
    creator_id = 1  # Replace with dynamic creator ID from session or state
    try:
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        
        # messages table uses booking_id not request_id - hardcode unread to 0
        cursor.execute('''
            SELECT cr.id, cr.content_brief, cr.status, b.name AS brand_name,
            0 AS unread_count
            FROM collaboration_requests cr
            JOIN brands b ON cr.brand_id = b.id
            WHERE cr.creator_id = %s
            ORDER BY cr.created_at DESC
        ''', (creator_id,))
        
        submissions = cursor.fetchall()
        conn.close()
        return jsonify(submissions)
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/spotlight-brands', methods=['GET'])
def get_spotlight_brands():
    try:
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        
        # Fetch spotlight brands including logo URLs
        cursor.execute('SELECT id, name, description, logo FROM brands WHERE spotlight = TRUE LIMIT 6')
        brands = cursor.fetchall()
        
        conn.close()
        
        return jsonify({'brands': brands})
    except Exception as e:
        print(f"Error fetching spotlight brands: {e}")
        return jsonify({'error': str(e)}), 500


# Unauthenticated routes: never return account links (user_id, stripe_customer_id).
PUBLIC_BRAND_COLUMNS = (
    'id, name, description, category, website, created_at, spotlight, logo, '
    'application_url, application_method, form_platform'
)


@app.route('/brands', methods=['GET'])
def get_brands():
    try:
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        cursor.execute(f'SELECT {PUBLIC_BRAND_COLUMNS} FROM brands')
        brands = cursor.fetchall()
        conn.close()

        return jsonify(brands)
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/brands/<int:brand_id>', methods=['GET'])
def get_brand(brand_id):
    try:
        conn = get_db_connection()  # Your DB connection function
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        cursor.execute(f'SELECT {PUBLIC_BRAND_COLUMNS} FROM brands WHERE id = %s', (brand_id,))
        brand = cursor.fetchone()
        conn.close()
        if not brand:
            app.logger.info(f"Brand with ID {brand_id} not found")
            return jsonify({'error': 'Brand not found'}), 404
        return jsonify(brand), 200
    except Exception as e:
        app.logger.error(f"Error fetching brand {brand_id}: {str(e)}")
        return jsonify({'error': str(e)}), 500


@app.route('/brands/<int:brand_id>/social-posts', methods=['GET'])
def get_brand_social_posts(brand_id):
    try:
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        cursor.execute('SELECT * FROM social_posts WHERE brand_id = %s ORDER BY created_at DESC LIMIT 3', (brand_id,))
        posts = cursor.fetchall()
        conn.close()
        if not posts:
            app.logger.info(f"No social posts found for brand {brand_id}")
            return jsonify([]), 200
        app.logger.info(f"Fetched social posts for brand {brand_id}: {posts}")
        return jsonify(posts), 200
    except Exception as e:
        app.logger.error(f"Error fetching social posts for brand {brand_id}: {str(e)}")
        return jsonify({'error': str(e)}), 500


@app.route('/create-campaign', methods=['POST'])
def create_campaign():
    try:
        # Parse the JSON data from the request
        data = request.get_json()

        # Extract data for the new table structure
        brand_id = data.get("brand_id", 1)
        campaign_name = data.get("campaign_name")
        product_url = data.get("product_url")
        campaign_description = data.get("campaign_description")
        target_audience_location = data.get("target_audience_location", [])
        target_audience_age = data.get("target_audience_age", [])
        application_start_date = data.get("application_start_date")
        application_end_date = data.get("application_end_date")
        deliverables = data.get("deliverables", [])
        number_of_creators = data.get("number_of_creators")
        budget = data.get("budget")
        currency = data.get("currency")
        gift_free_products = data.get("gift_free_products")
        created_at = datetime.now()
        status = 'active'

        # Check for missing required fields and log them
        required_fields = {
            "campaign_name": campaign_name,
            "product_url": product_url,
            "campaign_description": campaign_description,
            "application_start_date": application_start_date,
            "application_end_date": application_end_date,
            "budget": budget
        }
        missing_fields = [field for field, value in required_fields.items() if value is None]
        
        if missing_fields:
            print(f"Missing required fields: {missing_fields}")
            return jsonify({"error": f"Missing required fields: {', '.join(missing_fields)}"}), 400

        # Connect to the database
        conn = get_db_connection()
        cursor = conn.cursor()

        # Insert into campaigns
        cursor.execute('''
            INSERT INTO campaigns (
                brand_id, campaign_name, product_url, campaign_description, 
                target_audience_location, target_audience_age, application_start_date, application_end_date, 
                deliverables, number_of_creators, budget, currency, gift_free_products, 
                created_at, status
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ''', (
            brand_id, campaign_name, product_url, campaign_description, 
            target_audience_location, target_audience_age, application_start_date, application_end_date, 
            deliverables, number_of_creators, budget, currency, gift_free_products, 
            created_at, status
        ))

        conn.commit()
        conn.close()

        return jsonify({"message": "Campaign created successfully!"}), 201

    except Exception as e:
        print(f"Error creating campaign: {str(e)}")
        return jsonify({"error": str(e)}), 500
        

@app.route('/campaigns', methods=['GET'])
def get_campaigns():
    try:
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        # Updated SQL query to join Campaigns and Brands for full data, without status filtering
        cursor.execute('''
            SELECT 
                       
                c.brand_id, 
                c.id, 
                c.campaign_name, 
                c.campaign_description,    -- Fetch campaign description
                c.deliverables AS visibility,   -- Fetch deliverables as visibility
                c.budget, 
                c.application_start_date, 
                c.application_end_date,
                c.status,                  -- Include status to track each campaign's current state
                b.name AS brand_name,      -- Fetch brand name from Brands table
                b.logo AS brand_logo       -- Fetch brand logo from Brands table
            FROM campaigns c
            LEFT JOIN brands b ON c.brand_id = b.id
            ORDER BY c.created_at DESC;
        ''')
        
        campaigns = cursor.fetchall()
        return jsonify(campaigns)
        
    except Exception as e:
        print("Error fetching campaigns:", e)
        return jsonify({"error": "Failed to fetch campaigns"}), 500
    finally:
        cursor.close()
        conn.close()



@app.route('/campaigns/<int:id>', methods=['GET'])
def get_campaign(id):
    try:
        # Connect to the database
        conn = get_db_connection()
        cursor = conn.cursor()

        # Updated query to select only current columns
        cursor.execute('''
            SELECT id, brand_id, campaign_name, product_url, budget, 
                   application_start_date, application_end_date, target_audience_location, 
                   target_audience_age, deliverables, number_of_creators, currency, 
                   gift_free_products, campaign_description, status, created_at
            FROM campaigns
            WHERE id = %s
        ''', (id,))

        # Fetch and check if campaign exists
        campaign = cursor.fetchone()
        if campaign is None:
            return jsonify({"error": "Campaign not found"}), 404

        # Construct a dictionary with fetched campaign data
        campaign_data = {
            "id": campaign[0],
            "brand_id": campaign[1],
            "campaign_name": campaign[2],
            "product_url": campaign[3],
            "budget": campaign[4],
            "application_start_date": campaign[5],
            "application_end_date": campaign[6],
            "target_audience_location": campaign[7],
            "target_audience_age": campaign[8],
            "deliverables": campaign[9],
            "number_of_creators": campaign[10],
            "currency": campaign[11],
            "gift_free_products": campaign[12],
            "campaign_description": campaign[13],
            "status": campaign[14],
            "created_at": campaign[15]
        }

        # Close the database connection
        conn.close()

        return jsonify(campaign_data)

    except Exception as e:
        app.logger.error(f"Error fetching campaign: {str(e)}")
        return jsonify({"error": "An error occurred while fetching the campaign"}), 500


@app.route('/campaigns/<int:id>', methods=['PUT'])
def update_campaign(id):
    try:
        # Parse the incoming JSON request
        data = request.get_json()

        # Only allow specific fields for update
        allowed_fields = ["product_url", "campaign_description", "application_start_date", "application_end_date"]
        
        # Check if all required editable fields are provided
        missing_fields = [field for field in allowed_fields if field not in data]
        if missing_fields:
            return jsonify({"error": f"Missing required fields: {missing_fields}"}), 400

        # Connect to the database
        conn = get_db_connection()
        cursor = conn.cursor()

        # Update only the allowed fields in the campaigns table
        cursor.execute('''
            UPDATE campaigns 
            SET product_url = %s,
                campaign_description = %s,
                application_start_date = %s,
                application_end_date = %s
            WHERE id = %s
        ''', (
            data["product_url"],
            data["campaign_description"],
            data["application_start_date"],
            data["application_end_date"],
            id
        ))

        # Commit changes and close the connection
        conn.commit()
        conn.close()

        # Return success response
        return jsonify({"message": "Campaign updated successfully!"}), 200

    except Exception as e:
        app.logger.error(f"Error updating campaign: {str(e)}")
        return jsonify({"error": str(e)}), 500


# Route to update campaign status (Turn off, Pause, Resume)
@app.route('/campaigns/<int:id>/status', methods=['PUT'])
def update_campaign_status(id):
    try:
        # Parse the incoming JSON request
        data = request.json
        
        # Extract the new status
        new_status = data.get('status')
        
        # Validate status
        if new_status not in ['active', 'paused', 'inactive']:
            return jsonify({"error": "Invalid status"}), 400

        # Connect to the database
        conn = get_db_connection()
        cursor = conn.cursor()

        # Update the campaign status in the database
        cursor.execute('''
            UPDATE campaigns 
            SET status = %s
            WHERE id = %s
        ''', (new_status, id))

        conn.commit()
        conn.close()

        # Return success response
        return jsonify({"message": "Campaign status updated successfully!"}), 200

    except Exception as e:
        print(f"Error updating campaign status: {str(e)}")
        return jsonify({"error": str(e)}), 500

@app.route('/active-campaigns', methods=['GET'])
def get_active_campaigns():
    try:
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        
        # Fetch active campaigns from the 'campaigns' table
        cursor.execute('SELECT * FROM campaigns WHERE status = %s', ('active',))
        active_campaigns = cursor.fetchall()
        
        conn.close()
        
        if not active_campaigns:
            return jsonify({'message': 'No active campaigns found.'}), 404
        
        return jsonify(active_campaigns), 200
    except Exception as e:
        app.logger.error(f"Error fetching active campaigns: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/apply-to-campaign', methods=['POST'])
def apply_to_campaign():
    data = request.json
    creator_id = data.get('creator_id')
    campaign_id = data.get('campaign_id')

    try:
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        # Fetch campaign and brand data
        cursor.execute('SELECT * FROM campaigns WHERE id = %s', (campaign_id,))
        campaign_data = cursor.fetchone()

        if not campaign_data:
            return jsonify({'error': 'Campaign not found'}), 404

        # Insert application into campaign_applications table
        cursor.execute('''
            INSERT INTO campaign_applications (creator_id, campaign_id, brand_id)
            VALUES (%s, %s, %s)
        ''', (
            creator_id,
            campaign_id,
            campaign_data['brand_id']
        ))

        conn.commit()
        conn.close()

        return jsonify({'message': 'Successfully applied to the campaign!'}), 201
    except Exception as e:
        print(f"Error applying to campaign: {str(e)}")
        return jsonify({'error': str(e)}), 500

@app.route('/campaign-applications', methods=['GET'])
def get_campaign_applications():
    try:
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        # Assuming you want to fetch applications for a specific brand
        brand_id = 1  # Replace with the actual brand's ID, possibly from the session
        
        # Query to fetch applications for the brand's campaigns
        cursor.execute('''
            SELECT ca.id, ca.creator_id, c.name as creator_name, c.followers_count, cp.campaign_name
            FROM campaign_applications ca
            JOIN creators c ON ca.creator_id = c.id
            JOIN campaigns cp ON ca.campaign_id = cp.id
            WHERE cp.brand_id = %s
        ''', (brand_id,))
        
        applications = cursor.fetchall()
        conn.close()

        return jsonify(applications), 200
    except Exception as e:
        print(f"Error fetching campaign applications: {str(e)}")
        return jsonify({'error': str(e)}), 500

@app.route('/applications/<int:application_id>/accept', methods=['PUT'])
def accept_application(application_id):
    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        # Update the application's status to 'accepted'
        cursor.execute('''
            UPDATE collaboration_requests
            SET status = 'accepted'
            WHERE id = %s
        ''', (application_id,))

        conn.commit()
        conn.close()

        # Optionally, you can send a notification to the creator here
        return jsonify({'message': 'Application accepted successfully!'}), 200

    except Exception as e:
        print(f"Error accepting application: {e}")
        return jsonify({'error': str(e)}), 500


# Route to decline a collaboration request with a reason
@app.route('/applications/<int:id>/decline', methods=['PUT'])
def decline_application(id):
    data = request.json
    reason = data.get('reason', '')
    
    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        # Check if the collaboration request exists
        cursor.execute("SELECT * FROM collaboration_requests WHERE id = %s", (id,))
        application = cursor.fetchone()

        if application:
            # Update the collaboration request status to 'declined' and add the reason
            cursor.execute('''
                UPDATE collaboration_requests
                SET status = %s, decline_reason = %s
                WHERE id = %s
            ''', ('declined', reason, id))
            conn.commit()

            return jsonify({"message": "Collaboration request declined successfully"}), 200
        else:
            return jsonify({"error": "Collaboration request not found"}), 404

    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/applications/<int:application_id>/inquire', methods=['PUT'])
def inquire_application(application_id):
    try:
        data = request.json
        inquiry_message = data.get('inquiry_message')
        
        conn = get_db_connection()
        cursor = conn.cursor()
        
        # Update the collaboration request with the inquiry message and set the status to 'Waiting for Creator Response'
        cursor.execute('''
            UPDATE collaboration_requests
            SET inquire_message = %s, status = %s
            WHERE id = %s
        ''', (inquiry_message, 'Waiting for Creator Response', application_id))
        
        conn.commit()
        conn.close()
        
        return jsonify({'message': 'Inquiry sent successfully!'}), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500



# API for sending messages
# NOTE: messages table uses booking_id, not request_id - this endpoint is deprecated
@app.route('/messages', methods=['POST'])
def send_message():
    return jsonify({'error': 'This messaging endpoint is not available'}), 501




# NOTE: messages table uses booking_id, not request_id - returning empty for now
@app.route('/messages/<int:request_id>', methods=['GET'])
def get_messages_for_request(request_id):
    return jsonify([]), 200


@app.route('/reply-inquiry/<int:id>', methods=['POST'])
def reply_inquiry(id):
    try:
        data = request.json
        reply_message = data.get('message')
        conn = get_db_connection()
        cursor = conn.cursor()
        # Only update collaboration_requests - messages table uses booking_id not request_id
        cursor.execute('''
            UPDATE collaboration_requests
            SET inquire_message = %s, status = %s
            WHERE id = %s
        ''', (reply_message, 'Waiting for Brand Response', id))
        conn.commit()
        conn.close()
        return jsonify({'message': 'Reply sent successfully'}), 200
    except Exception as e:
        app.logger.error(f"Error in reply_inquiry: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/messages/booking/<int:booking_id>', methods=['POST'])
def send_booking_message(booking_id):
    try:
        data = request.json
        message_text = data.get('message')
        sender_type = data.get('sender_type')  # 'brand' or 'creator'
        if not message_text or not sender_type:
            app.logger.error("Missing message or sender_type")
            return jsonify({'error': 'Message and sender_type are required'}), 400

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        cursor.execute("SELECT id, creator_id, brand_id FROM bookings WHERE id = %s", (booking_id,))
        booking = cursor.fetchone()
        if not booking:
            app.logger.error(f"Booking ID {booking_id} not found")
            conn.close()
            return jsonify({'error': 'Booking not found'}), 404

        cursor.execute(
            '''
            INSERT INTO messages (booking_id, sender_type, message, created_at, is_read)
            VALUES (%s, %s, %s, NOW(), %s)
            RETURNING id
            ''',
            (booking_id, sender_type, message_text, False)
        )
        message_id = cursor.fetchone()['id']
        app.logger.info(f"Message inserted: ID {message_id} for booking {booking_id}")

        # Notify recipient via email
        recipient_id = booking['brand_id'] if sender_type == 'creator' else booking['creator_id']
        recipient_role = 'brand' if sender_type == 'creator' else 'creator'
        cursor.execute('SELECT username FROM creators WHERE id = %s', (booking['creator_id'],))
        creator = cursor.fetchone()
        cursor.execute('SELECT name FROM brands WHERE id = %s', (booking['brand_id'],))
        brand = cursor.fetchone()

        sender_name = creator['username'] if creator and sender_type == 'creator' else (brand['name'] if brand else 'Unknown Brand')
        app.logger.debug(f"Sender name: {sender_name}, sender_type: {sender_type}")

        if recipient_role == 'creator':
            cursor.execute('SELECT user_id FROM creators WHERE id = %s', (recipient_id,))
        else:
            cursor.execute('SELECT user_id FROM brands WHERE id = %s', (recipient_id,))
        recipient = cursor.fetchone()

        if not recipient or not recipient['user_id']:
            app.logger.error(f"No valid user_id found for recipient_id {recipient_id} (role: {recipient_role})")
        else:
            app.logger.debug(f"Recipient found: user_id={recipient['user_id']}, role={recipient_role}")
            try:
                create_notification(
                    user_id=recipient['user_id'],
                    user_role=recipient_role,
                    event_type='NEW_MESSAGE',
                    data={
                        'booking_id': booking_id,
                        'message_id': message_id,
                        'sender_name': sender_name,
                        'message_text': message_text
                    },
                    should_send_email=True
                )
                app.logger.info(f"Notification triggered for message {message_id}, user_id={recipient['user_id']}, role={recipient_role}")
            except Exception as e:
                app.logger.error(f"Failed to send notification for message {message_id} in booking {booking_id}: {str(e)}")
                # Continue execution despite notification failure

        conn.commit()
        app.logger.info(f"Message sent for booking {booking_id} by {sender_type}")
        cursor.close()
        conn.close()
        return jsonify({'message': 'Message sent successfully'}), 201
    except Exception as e:
        app.logger.error(f"Error sending message for booking {booking_id}: {str(e)}")
        if 'conn' in locals():
            conn.close()
        return jsonify({'error': str(e)}), 500

        
@app.route('/messages/booking/<int:booking_id>', methods=['GET'])
def get_booking_messages(booking_id):
    try:
        user_role = session.get('user_role')
        print(f"📌 Fetching messages for booking {booking_id} with role={user_role}")

        if not user_role:
            print("❌ No user_role in session")
            return jsonify({'error': 'Unauthorized: No user role in session'}), 403

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        # Fetch messages
        cursor.execute('''
            SELECT * FROM messages WHERE booking_id = %s ORDER BY created_at ASC
        ''', (booking_id,))
        messages = cursor.fetchall()

        # Mark messages from the opposite role as read
        opposite_sender = 'creator' if user_role == 'brand' else 'brand'
        cursor.execute('''
            UPDATE messages
            SET is_read = TRUE
            WHERE booking_id = %s AND sender_type = %s AND is_read = FALSE
        ''', (booking_id, opposite_sender))

        conn.commit()
        print(f"📌 Fetched {len(messages)} messages for booking {booking_id}, marked {opposite_sender} messages as read")
        cursor.close()
        conn.close()
        return jsonify(messages), 200
    except Exception as e:
        print(f"🔥 Error fetching messages for booking {booking_id}: {str(e)}")
        return jsonify({'error': str(e)}), 500

@app.route('/applications/<int:id>/update-status', methods=['PUT'])
def update_application_status(id):
    data = request.json
    new_status = data.get('status')
    
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        
        # Update the status of the application
        cursor.execute('''
            UPDATE collaboration_requests
            SET status = %s
            WHERE id = %s
        ''', (new_status, id))
        
        conn.commit()
        conn.close()

        return jsonify({'message': 'Status updated successfully!'}), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500

    finally:
        cursor.close()
        conn.close()


def email_verification_on_hold():
    """Skip verification emails until Gmail quota resets. Set SKIP_EMAIL_VERIFICATION=0 to restore."""
    return os.getenv('SKIP_EMAIL_VERIFICATION', '1').strip().lower() in ('1', 'true', 'yes')


def _is_smtp_daily_limit_error(exc) -> bool:
    text = str(exc).lower()
    return (
        '5.4.5' in text
        or 'daily user sending limit' in text
        or 'sending limit exceeded' in text
    )


def send_verification_email(email, token, first_name=None):
    """
    Send email verification link to user using lifecycle template.
    Raises exception if sending fails.
    """
    from jinja2 import Environment, FileSystemLoader

    base_url = get_base_url()
    verification_url = f"{base_url}/verify-email?token={token}"
    app.logger.info(f"🔍 Environment detection - using base URL: {base_url}")

    if email_verification_on_hold():
        app.logger.warning(f"⏸️ Email verification on hold; not sending to {email}")
        return

    smtp_server = os.getenv('SMTP_SERVER', 'smtp.gmail.com')
    smtp_port = int(os.getenv('SMTP_PORT', 587))
    # Keep verification off the marketing mailbox when a dedicated sender exists.
    smtp_username = os.getenv('SMTP_TRANSACTIONAL_USERNAME') or os.getenv('SMTP_USERNAME')
    smtp_password = os.getenv('SMTP_TRANSACTIONAL_PASSWORD') or os.getenv('SMTP_PASSWORD')

    app.logger.info(f"📧 Preparing verification email for {email}")
    app.logger.info(f"🔗 Verification URL: {verification_url}")

    if not smtp_username or not smtp_password:
        app.logger.error("🔥 SMTP credentials not configured!")
        raise ValueError("SMTP credentials missing")

    # Load and render lifecycle template
    template_dir = os.path.join(os.path.dirname(__file__), 'templates')
    jinja_env = Environment(loader=FileSystemLoader(template_dir))
    template = jinja_env.get_template('lifecycle/01_verification.html')

    context = {
        'first_name': first_name or 'there',
        'verify_url': verification_url,
    }
    html_body = template.render(**context)

    # Plain text fallback
    text_body = f"""
Hi {first_name or 'there'},

Welcome to Newcollab. Click below to verify your email and get started:
{verification_url}

Your verification link expires in 24 hours.

If you didn't sign up, ignore this email.

Your Newcollab Manager
    """

    msg = MIMEMultipart('alternative')
    msg['From'] = f"Newcollab team <{smtp_username}>"
    msg['To'] = email
    msg['Subject'] = 'Verify your Newcollab account'

    msg.attach(MIMEText(text_body, 'plain'))
    msg.attach(MIMEText(html_body, 'html'))

    try:
        app.logger.info(f"📤 Connecting to SMTP server {smtp_server}:{smtp_port}")
        with smtplib.SMTP(smtp_server, smtp_port, timeout=10) as server:
            server.starttls()
            app.logger.info(f"🔐 Authenticating as {smtp_username}")
            server.login(smtp_username, smtp_password)
            app.logger.info(f"📨 Sending email to {email}")
            server.sendmail(smtp_username, email, msg.as_string())

        app.logger.info(f"✅ Verification email successfully sent to {email}")

    except smtplib.SMTPAuthenticationError as e:
        app.logger.error(f"🔥 SMTP Authentication failed: {str(e)}")
        raise
    except smtplib.SMTPException as e:
        app.logger.error(f"🔥 SMTP error: {str(e)}")
        raise
    except Exception as e:
        app.logger.error(f"🔥 Email sending error: {str(e)}")
        app.logger.error(traceback.format_exc())
        raise


def generate_verification_token(email):
    """Generate a JWT verification token valid for 24 hours"""
    secret_key = os.getenv('JWT_SECRET_KEY')
    token = pyjwt.encode({
        'sub': email,
        'iat': int(time.time()),
        'exp': int(time.time()) + 86400  # 24 hour expiry
    }, secret_key, algorithm='HS256')
    app.logger.info(f"🔐 Generated verification token for {email}")
    return token

@app.route('/api/resend-verification', methods=['POST'])
def resend_verification():
    email = None
    try:
        data = request.get_json()
        email = data.get('email')
        if not email:
            return jsonify({'error': 'Email is required'}), 400

        if email_verification_on_hold():
            conn = get_db_connection()
            cursor = conn.cursor(cursor_factory=RealDictCursor)
            cursor.execute("UPDATE users SET is_verified = true WHERE email = %s", (email,))
            conn.commit()
            conn.close()
            return jsonify({
                'message': 'Verification is paused. You can continue setup.',
                'verified': True,
                'redirect_url': '/onboarding',
            }), 200

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        cursor.execute("SELECT id, first_name, is_verified, verification_token FROM users WHERE LOWER(email) = LOWER(%s)", (email,))
        user = cursor.fetchone()
        if not user:
            conn.close()
            return jsonify({'error': 'Email not found'}), 404
        if user['is_verified']:
            conn.close()
            return jsonify({'error': 'Email already verified'}), 400

        verification_token = generate_verification_token(email)
        cursor.execute(
            "UPDATE users SET verification_token = %s WHERE email = %s",
            (verification_token, email)
        )
        conn.commit()
        conn.close()

        send_verification_email(email, verification_token, first_name=user.get('first_name'))
        return jsonify({'message': 'Verification email resent successfully'}), 200
    except Exception as e:
        app.logger.error(f"🔥 Resend verification error: {str(e)}\n{traceback.format_exc()}")
        if _is_smtp_daily_limit_error(e) and email:
            try:
                conn = get_db_connection()
                cursor = conn.cursor(cursor_factory=RealDictCursor)
                cursor.execute(
                    "UPDATE users SET is_verified = true WHERE email = %s",
                    (email,)
                )
                conn.commit()
                conn.close()
            except Exception:
                pass
            return jsonify({
                'message': 'Email sending is delayed. Your account is verified. You can continue setup.',
                'verified': True,
                'redirect_url': '/onboarding',
            }), 200
        if 'conn' in locals():
            conn.rollback()
            conn.close()
        return jsonify({'error': f'Failed to resend verification email: {str(e)}'}), 500



@app.route('/register/brand', methods=['POST'])
def register_brand():
    try:
        app.logger.info("🟢 Processing Brand Registration...")
        app.logger.info("Form Data: %s", request.form.to_dict())
        app.logger.info("Files Received: %s", request.files)

        # Validate required fields
        required_fields = ['firstName', 'lastName', 'email', 'password', 'brandName', 'brandWebsite', 'brandDescription']
        missing_fields = [field for field in required_fields if not request.form.get(field)]
        if missing_fields:
            error_msg = f'Missing required fields: {", ".join(missing_fields)}'
            app.logger.error(f"🔥 Validation error: {error_msg}")
            return jsonify({'error': error_msg}), 400

        # Extract fields
        first_name = _clean_person_name(request.form.get('firstName'))
        last_name = _clean_person_name(request.form.get('lastName'))
        email = _norm_email(request.form.get('email'))
        phone = request.form.get('phone')
        country = request.form.get('country')
        password = request.form.get('password')
        brand_name = _clean_person_name(request.form.get('brandName'))
        brand_website = request.form.get('brandWebsite')
        brand_description = request.form.get('brandDescription')
        categories = request.form.get('categories')
        terms_accepted = request.form.get('termsAccepted') == 'true'
        role = request.form.get('role', 'brand')
        post_urls = json.loads(request.form.get('postUrls', '[]'))

        # Length validations
        if len(first_name) > 255:
            return jsonify({'error': 'First name exceeds 255 characters'}), 400
        if len(last_name) > 100:
            return jsonify({'error': 'Last name exceeds 100 characters'}), 400
        if len(email) > 100:
            return jsonify({'error': 'Email exceeds 100 characters'}), 400
        if phone and len(phone) > 20:
            return jsonify({'error': 'Phone number exceeds 20 characters'}), 400
        if country and len(country) > 100:
            return jsonify({'error': 'Country name exceeds 100 characters'}), 400
        if len(brand_name) > 255:
            return jsonify({'error': 'Brand name exceeds 255 characters'}), 400
        if len(brand_website) > 255:
            return jsonify({'error': 'Website URL exceeds 255 characters'}), 400
        if len(brand_description) > 150:
            return jsonify({'error': 'Brand description exceeds 150 characters'}), 400
        if categories and len(categories) > 2000:
            return jsonify({'error': 'Categories exceed 2000 characters'}), 400
        for url in post_urls:
            if url and len(url) > 255:
                return jsonify({'error': 'Social post URL exceeds 255 characters'}), 400

        # Validate terms
        if not terms_accepted:
            return jsonify({'error': 'You must accept the terms and conditions'}), 400

        # Validate and upload logo
        if 'brandLogo' not in request.files:
            app.logger.error("🔥 No brand logo file provided")
            return jsonify({'error': 'No brand logo file provided'}), 400
        file = request.files['brandLogo']
        app.logger.info(f"🟢 brandLogo type: {type(file)}, value: {file}")
        if not file or not allowed_file(file.filename):
            app.logger.error("🔥 Invalid or missing brand logo file")
            return jsonify({'error': 'Invalid file format. Only PNG or JPEG allowed'}), 400

        logo_url = upload_file_to_supabase(file, SUPABASE_BUCKET)
        if not logo_url:
            app.logger.error("🔥 Failed to upload brand logo to Supabase")
            return jsonify({'error': 'Failed to upload brand logo'}), 500

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        # Check if email exists
        cursor.execute("SELECT id FROM users WHERE LOWER(email) = LOWER(%s)", (email,))
        if cursor.fetchone():
            conn.close()
            return jsonify({"error": "This email is already registered. Please use another email or log in."}), 400

        # Generate verification token
        verification_token = generate_verification_token(email)
        hashed_password = bcrypt.hashpw(password.encode('utf-8'), bcrypt.gensalt()).decode()

        skip_verify = email_verification_on_hold()

        # Insert user
        cursor.execute(
            '''
            INSERT INTO users (first_name, last_name, email, phone, country, password, role, is_verified, verification_token, last_login)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, NOW()) RETURNING id
            ''',
            (first_name, last_name, email, phone, country, hashed_password, role, skip_verify, verification_token)
        )
        user_id = cursor.fetchone()['id']
        app.logger.info(f"🟢 Inserted user with ID: {user_id}")

        # Insert brand
        cursor.execute(
            '''
            INSERT INTO brands (name, description, category, website, user_id, logo)
            VALUES (%s, %s, %s, %s, %s, %s) RETURNING id
            ''',
            (brand_name, brand_description, categories, brand_website, user_id, logo_url)
        )
        brand_id = cursor.fetchone()['id']
        app.logger.info(f"🟢 Inserted brand with ID: {brand_id}")

        # Insert social posts
        for post_url in post_urls:
            if post_url:
                cursor.execute(
                    'INSERT INTO social_posts (brand_id, post_url) VALUES (%s, %s)',
                    (brand_id, post_url)
                )

        conn.commit()

        if skip_verify:
            app.logger.warning(f"⏸️ Email verification on hold; brand {email} auto-verified")
        else:
            try:
                send_verification_email(email, verification_token, first_name=first_name)
            except Exception as email_error:
                app.logger.error(f"⚠️ Failed to send brand verification email to {email}: {str(email_error)}")
                cursor.execute("UPDATE users SET is_verified = true WHERE id = %s", (user_id,))
                conn.commit()

        # Store user session
        session['user_id'] = user_id
        session['user_role'] = role
        session['brand_id'] = brand_id
        session.modified = True
        app.logger.info(f"🟢 Session Set: user_id={session.get('user_id')}, role={session.get('user_role')}, brand_id={session.get('brand_id')}")

        base_url = os.getenv('BASE_URL', 'https://newcollab.co')
        redirect_url = (
            f'{base_url}/brand/dashboard/overview' if skip_verify
            else f'{base_url}/verify-email-pending'
        )
        return jsonify({
            'message': 'Registration successful. Continue setup.' if skip_verify else 'Registration successful, please verify your email',
            'redirect_url': redirect_url,
            'user_role': role,
            'user_id': user_id,
            'brand_id': brand_id
        }), 201

    except Exception as e:
        app.logger.error(f"🔥 Registration error: {str(e)}\n{traceback.format_exc()}")
        if 'conn' in locals():
            conn.rollback()
        return jsonify({'error': f'Failed to register brand: {str(e)}'}), 500
    finally:
        if 'cursor' in locals():
            cursor.close()
        if 'conn' in locals():
            conn.close()


def _email_codes_exist(cursor):
    cursor.execute("SELECT to_regclass('public.email_codes') IS NOT NULL AS ok")
    row = cursor.fetchone()
    if not row:
        return False
    return bool(row.get('ok') if isinstance(row, dict) else row[0])


def _email_code_pending(user_id):
    """This signup still owes its email code. Never raises; False when unsure."""
    if not user_id:
        return False
    conn = None
    try:
        from services import email_code
        conn = get_db_connection()
        return email_code.pending(conn, user_id)
    except Exception as err:
        app.logger.warning(f"email code check skipped user={user_id}: {err}")
        return False
    finally:
        if conn:
            conn.close()


EMAIL_CODE_REQUIRED = {'success': False, 'error': 'email_code_required',
                       'message': 'Enter the code we emailed you to continue.'}


@app.route('/api/auth/email-code/verify', methods=['POST'])
def email_code_verify():
    from services import email_code
    user_id = session.get('user_id')
    if not user_id:
        return jsonify({'success': False, 'error': 'Not authenticated'}), 401
    code = str((request.get_json(silent=True) or {}).get('code') or '')
    conn = get_db_connection()
    try:
        result = email_code.check(conn, user_id, code)
    finally:
        conn.close()
    if result == 'ok':
        return jsonify({'success': True, 'redirect_url': '/onboarding'})
    return jsonify({'success': False, 'error': result, 'message': email_code.MESSAGES.get(result, '')}), 400


@app.route('/api/auth/email-code/resend', methods=['POST'])
def email_code_resend():
    from services import email_code
    user_id = session.get('user_id')
    if not user_id:
        return jsonify({'success': False, 'error': 'Not authenticated'}), 401
    conn = get_db_connection()
    try:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute('SELECT email, first_name FROM users WHERE id = %s', (user_id,))
        user = cur.fetchone()
        if not user:
            return jsonify({'success': False, 'error': 'User not found'}), 404
        out = email_code.issue(conn, user_id, user['email'], user.get('first_name') or '')
    finally:
        conn.close()
    if out.get('sent'):
        return jsonify({'success': True, 'retry_in': out.get('retry_in', 30)})
    if out.get('reason') == 'verified':
        return jsonify({'success': True, 'verified': True})
    return jsonify({'success': False, 'error': out.get('reason'), 'retry_in': out.get('retry_in', 30),
                    'message': email_code.MESSAGES.get(out.get('reason'), '')}), 429 if out.get('reason') in (
                        'cooldown', 'hourly_limit') else 502


@app.route('/register/creator/account', methods=['POST', 'OPTIONS'])
def register_creator_account():
    if request.method == 'OPTIONS':
        response = make_response()
        origin = request.headers.get('Origin', '')
        allowed = ['https://app.newcollab.co', 'https://newcollab.co', 'http://localhost:3000']
        response.headers['Access-Control-Allow-Origin'] = origin if origin in allowed else 'https://app.newcollab.co'
        response.headers['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization, X-CSRF-Token'
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        return response, 200

    try:
        # Region check FIRST - block restricted regions before any processing
        if is_request_from_restricted_region():
            app.logger.warning("🚫 Creator signup blocked - restricted region")
            return jsonify({'error': 'Service not available in your region'}), 403

        # Handle both JSON and form data
        if request.is_json:
            data = request.get_json()
        else:
            data = request.form

        # v4 signup: only email + password required at registration
        # first_name, last_name are optional (collected later via profile completeness)
        email = data.get('email', '').strip().lower()
        password = data.get('password', '')
        terms_accepted = data.get('terms_accepted', data.get('termsAccepted', False))

        # Validate required fields
        if not email or not password:
            return jsonify({'error': 'Email and password are required'}), 400

        if len(password) < 8:
            return jsonify({'error': 'Password must be at least 8 characters'}), 400

        # Optional fields (for backwards compat with old form)
        first_name = _clean_person_name(data.get('firstName', data.get('first_name', '')))
        last_name = _clean_person_name(data.get('lastName', data.get('last_name', '')))
        pr_list_signup = data.get('pr_list_signup') in ('true', True, '1')

        # Optional: the creators row is created at onboarding step 1, which applies it from the session.
        try:
            signup_country = creator_country.validate(data.get('country'), data.get('country_other'))
        except CountryError as country_err:
            return jsonify({'error': str(country_err)}), 400

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        cursor.execute("SELECT id FROM users WHERE LOWER(email) = LOWER(%s)", (email,))
        if cursor.fetchone():
            conn.close()
            return jsonify({"error": "Email already registered"}), 400

        verification_token = generate_verification_token(email)
        hashed_password = bcrypt.hashpw(password.encode('utf-8'), bcrypt.gensalt()).decode()

        column_exists = False
        try:
            cursor.execute("SELECT pr_list_signup FROM users LIMIT 1")
            column_exists = True
        except Exception:
            try:
                cursor.execute("ALTER TABLE users ADD COLUMN pr_list_signup BOOLEAN DEFAULT FALSE")
                conn.commit()
                column_exists = True
                app.logger.info("✅ Added pr_list_signup column to users table")
            except Exception as alter_error:
                app.logger.warning(f"⚠️ Could not add pr_list_signup column: {str(alter_error)}")

        # Verified by the 6-digit code on the next screen (services.email_code), not a link.
        is_verified = False

        if column_exists:
            cursor.execute(
                '''
                INSERT INTO users (first_name, last_name, email, password, role, is_verified, verification_token, pr_list_signup, last_login)
                VALUES (%s, %s, %s, %s, 'creator', %s, %s, %s, NOW())
                RETURNING id
                ''',
                (first_name or None, last_name or None, email, hashed_password, is_verified, verification_token, pr_list_signup)
            )
        else:
            cursor.execute(
                '''
                INSERT INTO users (first_name, last_name, email, password, role, is_verified, verification_token, last_login)
                VALUES (%s, %s, %s, %s, 'creator', %s, %s, NOW())
                RETURNING id
                ''',
                (first_name or None, last_name or None, email, hashed_password, is_verified, verification_token)
            )
        user_id = cursor.fetchone()['id']
        if signup_country[0]:
            creator_country.save_country(cursor, user_id, *signup_country)
        conn.commit()
        _record_promo_signup(conn, user_id, data.get('promo_code'))
        _record_signup_offer(conn, user_id, data.get('signup_ref'))

        code_sent = False
        try:
            from services import email_code
            code_sent = email_code.issue(conn, user_id, email, first_name or '', force=True).get('sent', False)
        except Exception as code_error:
            app.logger.error(f"⚠️ Signup code not sent to {email}: {code_error}")
            conn.rollback()
        if not code_sent:
            # Our email outage never blocks a signup: let them through, as before.
            cursor.execute("UPDATE users SET is_verified = true WHERE id = %s", (user_id,))
            if _email_codes_exist(cursor):
                cursor.execute("DELETE FROM email_codes WHERE user_id = %s", (user_id,))
            conn.commit()
            app.logger.warning(f"⚠️ Auto-verified {email}: signup code could not be sent")

        if pr_list_signup:
            app.logger.info(f"📋 PR list signup flag stored for {email}")

        session.clear()
        session['user_id'] = user_id
        session['user_role'] = 'creator'
        if signup_country[0]:
            session['signup_country'] = list(signup_country)
        session.permanent = True
        session.modified = True

        access_token = create_access_token(identity=str(user_id))  # PyJWT requires string subject
        base_url = get_base_url()

        if code_sent:
            message = 'Registration successful. Enter the code we emailed you.'
            redirect_url = f'{base_url}/verify-code'
        else:
            message = 'Registration successful. Continue setup.'
            redirect_url = f'{base_url}/onboarding'

        response = make_response(jsonify({
            'message': message,
            'redirect_url': redirect_url,
            'user_id': user_id,
            'access_token': access_token,
            'email_sent': code_sent,
            'email_verified': not code_sent,
        }), 201)
        set_access_cookies(response, access_token, max_age=86400)

        if os.getenv('FLASK_ENV') != 'production':
            response.set_cookie(
                'access_token_cookie',
                access_token,
                max_age=86400,
                secure=False,
                httponly=True,
                samesite='Lax',
                domain=None
            )

        response.set_cookie('session', session.sid, **_session_cookie_kwargs())

        return response

    except Exception as e:
        app.logger.error(f"🔥 Error registering creator account: {str(e)}")
        if 'conn' in locals():
            conn.rollback()
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cursor' in locals():
            cursor.close()
        if 'conn' in locals():
            conn.close()

@app.route('/register/creator', methods=['POST'])
def register_creator():
    try:
        app.logger.info("🟢 Processing Creator Registration...")
        app.logger.info("Form Data: %s", request.form.to_dict())
        app.logger.info("Files Received: %s", request.files)

        required_fields = ['firstName', 'lastName', 'email', 'password', 'bio', 'username']
        missing_fields = [field for field in required_fields if not request.form.get(field)]
        if missing_fields:
            return jsonify({'error': f'Missing required fields: {", ".join(missing_fields)}'}), 400

        first_name = _clean_person_name(request.form.get('firstName'))
        last_name = _clean_person_name(request.form.get('lastName'))
        email = _norm_email(request.form.get('email'))
        phone = request.form.get('phone')
        try:
            legacy_country = creator_country.validate(request.form.get('country'), request.form.get('country_other'))
        except CountryError as country_err:
            return jsonify({'error': str(country_err)}), 400
        # users.country keeps the English name; OTHER leaves it empty (see services/creator_country.py).
        country = creator_country.name_for(legacy_country[0]) or None
        password = request.form.get('password')
        bio = request.form.get('bio')
        username = request.form.get('username')
        primary_age_range = request.form.get('primaryAgeRange')

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        cursor.execute("SELECT id FROM users WHERE LOWER(email) = LOWER(%s)", (email,))
        if cursor.fetchone():
            conn.close()
            return jsonify({"error": "Email already registered"}), 400

        try:
            regions = json.loads(request.form.get('regions', '[]'))
            if legacy_country[0]:
                regions = creator_country.regions_for(legacy_country[0])
            interests = json.loads(request.form.get('interests', '[]'))
            social_links = json.loads(request.form.get('socialLinks', '[]'))
            portfolio_links = json.loads(request.form.get('portfolioLinks', '[]'))
        except json.JSONDecodeError:
            conn.close()
            return jsonify({'error': 'Invalid JSON format'}), 400

        from services.profile_quality import (
            ONBOARDING_PLATFORMS,
            UNSUPPORTED_ONBOARDING_PLATFORM_MESSAGE,
        )

        # Normalize all social handles
        for link in social_links:
            plat = str(link.get('platform') or '').strip().lower()
            if plat and plat not in ONBOARDING_PLATFORMS:
                conn.close()
                return jsonify({'error': UNSUPPORTED_ONBOARDING_PLATFORM_MESSAGE}), 400
            if link.get('handle'):
                raw_handle = link['handle']
                link['handle'] = normalize_social_handle(raw_handle, link.get('platform'))
                if raw_handle != link['handle']:
                    app.logger.info(f"📝 Handle normalized: '{raw_handle}' -> '{link['handle']}'")

        metrics = {
            "total_posts": int(request.form.get('totalPosts', 0)),
            "total_views": int(request.form.get('totalViews', 0)),
            "total_likes": int(request.form.get('totalLikes', 0)),
            "total_comments": int(request.form.get('totalComments', 0)),
            "total_shares": int(request.form.get('totalShares', 0)),
        }
        total_views = metrics["total_views"]
        engagement_rate = (
            round((metrics["total_likes"] + metrics["total_comments"] + metrics["total_shares"]) / total_views * 100, 2)
            if total_views > 0 else 0.0
        )
        if engagement_rate >= 1000:
            engagement_rate = 999.99

        followers_count = sum(
            int(link.get('followersCount', 0)) for link in social_links if str(link.get('followersCount', '')).isdigit()
        )

        if request.form.get('termsAccepted') != 'true':
            conn.close()
            return jsonify({'error': 'You must accept the terms and conditions'}), 400

        # Scrape profile image from social platforms instead of requiring file upload
        # This reduces Supabase storage usage and simplifies onboarding
        profile_pic_url = None

        # First, try to scrape from social links (TikTok/Instagram)
        if social_links:
            app.logger.info("📸 Attempting to scrape profile image from social links...")
            profile_pic_url = scrape_profile_image_url(social_links)

        # Fallback: if user uploaded an image, use that (backwards compatibility)
        if not profile_pic_url and 'imageProfile' in request.files:
            file = request.files['imageProfile']
            if file and allowed_file(file.filename):
                app.logger.info("📸 Using uploaded profile image as fallback")
                profile_pic_url = upload_file_to_supabase(file, SUPABASE_BUCKET)

        # If no image available, use empty string (can be updated later)
        if not profile_pic_url:
            app.logger.info("⚠️ No profile image available, continuing without one")
            profile_pic_url = ''

        skip_verify = email_verification_on_hold()
        verification_token = generate_verification_token(email)
        hashed_password = bcrypt.hashpw(password.encode('utf-8'), bcrypt.gensalt()).decode()

        cursor.execute(
            '''
            INSERT INTO users (first_name, last_name, email, phone, country, password, role, is_verified, verification_token, last_login)
            VALUES (%s, %s, %s, %s, %s, %s, 'creator', %s, %s, NOW())
            RETURNING id
            ''',
            (first_name, last_name, email, phone, country, hashed_password, skip_verify, verification_token)
        )
        user_id = cursor.fetchone()['id']

        cursor.execute(
            '''
            INSERT INTO creators
            (username, bio, followers_count, platforms, image_profile, social_links, user_id, niche, regions,
             primary_age_range, total_posts, total_views, total_likes, total_comments, total_shares, portfolio_links,
             engagement_rate)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id
            ''',
            (
                username, bio, followers_count, json.dumps([link['platform'] for link in social_links]),
                profile_pic_url, json.dumps(social_links), user_id, json.dumps(interests), json.dumps(regions),
                primary_age_range, metrics["total_posts"], metrics["total_views"], metrics["total_likes"],
                metrics["total_comments"], metrics["total_shares"], json.dumps(portfolio_links), engagement_rate
            )
        )
        creator_id = cursor.fetchone()['id']
        if legacy_country[0]:
            creator_country.save_country(cursor, user_id, *legacy_country)

        conn.commit()

        email_sent = False
        if skip_verify:
            app.logger.warning(f"⏸️ Email verification on hold; {email} auto-verified and sent to onboarding")
        else:
            try:
                send_verification_email(email, verification_token, first_name=first_name)
                email_sent = True
                app.logger.info(f"✅ Verification email sent successfully to {email}")
            except Exception as email_error:
                app.logger.error(f"⚠️ Failed to send verification email to {email}: {str(email_error)}")

        session.clear()
        session['user_id'] = user_id
        session['user_role'] = 'creator'
        session['creator_id'] = creator_id
        session.permanent = True
        session.modified = True

        if email_sent:
            message = 'Registration successful, please verify your email'
            redirect_url = '/verify-email-pending'
        else:
            message = 'Registration successful. Continue setup.'
            redirect_url = '/onboarding'

        return jsonify({
            'message': message,
            'redirect_url': redirect_url,
            'email_sent': email_sent
        }), 201

    except Exception as e:
        app.logger.error(f"🔥 Error registering creator: {str(e)}")
        if 'conn' in locals():
            conn.rollback()
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cursor' in locals():
            cursor.close()
        if 'conn' in locals():
            conn.close()

@app.route('/verify-email', methods=['GET'])
def debug_verify_email():
    app.logger.warning(f"🔥 Misrouted to /verify-email: Token={request.args.get('token')}, URL={request.url}")
    return jsonify({'error': 'Misrouted request. Expected /api/verify-email.'}), 400

@app.route('/api/pr-offers', methods=['GET', 'POST', 'OPTIONS'])
def pr_offers_handler():
    """
    Handle PR offers (GET to fetch, POST to create).
    PR offers are stored in the pr_offers table.
    """
    if request.method == 'OPTIONS':
        response = make_response('', 200)
        response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', '*')
        response.headers['Access-Control-Allow-Methods'] = 'GET, POST, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        return response
    
    if request.method == 'GET':
        return get_pr_offers()
    elif request.method == 'POST':
        return create_pr_offer()

def get_pr_offers():
    """Get all PR offers for a brand"""
    try:
        # Check session for brand user
        user_role = session.get('user_role')
        brand_id = session.get('brand_id')
        
        app.logger.info(f"PR Offers GET: Session check - user_role={user_role}, brand_id={brand_id}")
        
        if not user_role or user_role != 'brand':
            app.logger.warning(f"PR Offers GET: Unauthorized access attempt - user_role={user_role}")
            return jsonify({'error': 'Unauthorized: Brand access required'}), 403
            
        if not brand_id:
            app.logger.warning("PR Offers GET: No brand_id in session")
            return jsonify({'error': 'Brand ID required'}), 400
        
        conn = get_db_connection()
        if not conn:
            app.logger.error("PR Offers GET: Database connection failed")
            return jsonify({'error': 'Database connection failed'}), 500
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        
        # Query pr_offers table
        query = '''
            SELECT 
                po.id,
                po.brand_id,
                po.creator_id,
                po.offer_title,
                po.products_offered,
                po.products_value,
                po.deliverables_required,
                po.mandatory_requirements,
                po.content_deadline_days,
                po.status,
                po.shipping_address,
                po.tracking_number,
                po.shipped_at,
                po.product_received_at,
                po.content_submitted_at,
                po.content_urls,
                po.created_at,
                po.updated_at,
                po.accepted_at,
                po.declined_at,
                po.declined_reason,
                po.completed_at,
                po.notes,
                c.username AS creator_name,
                c.image_profile AS creator_profile,
                c.followers_count AS creator_followers
            FROM pr_offers po
            LEFT JOIN creators c ON po.creator_id = c.id
            WHERE po.brand_id = %s
            ORDER BY po.created_at DESC
        '''
        
        cursor.execute(query, (brand_id,))
        offers = cursor.fetchall()
        
        # Format the response
        formatted_offers = []
        for offer in offers:
            formatted_offers.append({
                'id': str(offer['id']),  # UUID to string
                'brand_id': offer['brand_id'],
                'creator_id': offer['creator_id'],
                'creator_name': offer.get('creator_name'),
                'creator_profile': offer.get('creator_profile'),
                'creator_followers': offer.get('creator_followers'),
                'offer_title': offer['offer_title'],
                'products_offered': offer['products_offered'],
                'products_value': float(offer['products_value']) if offer['products_value'] else None,
                'deliverables_required': offer['deliverables_required'],
                'mandatory_requirements': offer.get('mandatory_requirements'),
                'content_deadline_days': offer.get('content_deadline_days'),
                'status': offer['status'],
                'shipping_address': offer.get('shipping_address'),
                'tracking_number': offer.get('tracking_number'),
                'shipped_at': offer['shipped_at'].isoformat() if offer.get('shipped_at') else None,
                'product_received_at': offer['product_received_at'].isoformat() if offer.get('product_received_at') else None,
                'content_submitted_at': offer['content_submitted_at'].isoformat() if offer.get('content_submitted_at') else None,
                'content_urls': offer.get('content_urls', []),
                'created_at': offer['created_at'].isoformat() if offer.get('created_at') else None,
                'updated_at': offer['updated_at'].isoformat() if offer.get('updated_at') else None,
                'accepted_at': offer['accepted_at'].isoformat() if offer.get('accepted_at') else None,
                'declined_at': offer['declined_at'].isoformat() if offer.get('declined_at') else None,
                'declined_reason': offer.get('declined_reason'),
                'completed_at': offer['completed_at'].isoformat() if offer.get('completed_at') else None,
                'notes': offer.get('notes')
            })
        
        cursor.close()
        conn.close()
        
        app.logger.info(f"PR Offers GET: Returned {len(formatted_offers)} offers for brand_id={brand_id}")
        return jsonify(formatted_offers), 200
        
    except Exception as e:
        app.logger.error(f"PR Offers GET: Error fetching offers - {str(e)}")
        return jsonify({'error': str(e)}), 500

def create_pr_offer():
    """Create a new PR offer"""
    try:
        # Check session for brand user
        user_role = session.get('user_role')
        brand_id = session.get('brand_id')
        
        app.logger.info(f"PR Offers POST: Session check - user_role={user_role}, brand_id={brand_id}")
        
        if not user_role or user_role != 'brand':
            app.logger.warning(f"PR Offers POST: Unauthorized access attempt - user_role={user_role}")
            return jsonify({'error': 'Unauthorized: Brand access required'}), 403
            
        if not brand_id:
            app.logger.warning("PR Offers POST: No brand_id in session")
            return jsonify({'error': 'Brand ID required'}), 400
        
        data = request.get_json()
        
        # Validate required fields
        required_fields = ['creator_id', 'offer_title', 'products_offered', 'deliverables_required']
        for field in required_fields:
            if field not in data:
                return jsonify({'error': f'Missing required field: {field}'}), 400
        
        conn = get_db_connection()
        if not conn:
            app.logger.error("PR Offers POST: Database connection failed")
            return jsonify({'error': 'Database connection failed'}), 500
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        
        # Insert new PR offer
        query = '''
            INSERT INTO pr_offers (
                brand_id, creator_id, offer_title, products_offered, products_value,
                deliverables_required, mandatory_requirements, content_deadline_days,
                target_categories, status
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id, created_at
        '''
        
        cursor.execute(query, (
            brand_id,
            data['creator_id'],
            data['offer_title'],
            data['products_offered'],
            data.get('products_value'),
            json.dumps(data['deliverables_required']),
            data.get('mandatory_requirements'),
            data.get('content_deadline_days', 14),
            json.dumps(data.get('target_categories', [])),
            'pending'
        ))
        
        result = cursor.fetchone()
        conn.commit()
        cursor.close()
        conn.close()
        
        app.logger.info(f"PR Offers POST: Created offer {result['id']} for brand_id={brand_id}, creator_id={data['creator_id']}")
        
        return jsonify({
            'message': 'PR offer created successfully',
            'offer_id': str(result['id']),
            'created_at': result['created_at'].isoformat()
        }), 201
        
    except Exception as e:
        app.logger.error(f"PR Offers POST: Error creating offer - {str(e)}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/pr-offers/matched-creators', methods=['POST', 'OPTIONS'])
def get_matched_creators():
    """Find creators that match target categories for PR offers"""
    if request.method == 'OPTIONS':
        response = make_response('', 200)
        response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', '*')
        response.headers['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        return response
        
    try:
        data = request.get_json()
        target_categories = data.get('target_categories', [])
        
        if not target_categories:
            return jsonify({'creators': [], 'total_matched': 0}), 200
        
        conn = get_db_connection()
        if not conn:
            return jsonify({'error': 'Database connection failed'}), 500
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        
        # Query creators whose pr_wishlist contains any of the target categories
        query = '''
            SELECT 
                c.id,
                c.username,
                c.image_profile,
                c.followers_count,
                c.engagement_rate,
                c.niche,
                c.pr_wishlist,
                u.country
            FROM creators c
            JOIN users u ON c.user_id = u.id
            WHERE c.pr_wishlist IS NOT NULL
            AND c.pr_wishlist::jsonb ?| %s
            ORDER BY c.followers_count DESC
            LIMIT 50
        '''
        
        cursor.execute(query, (target_categories,))
        creators = cursor.fetchall()
        
        formatted_creators = []
        for creator in creators:
            formatted_creators.append({
                'id': creator['id'],
                'username': creator['username'],
                'name': creator['username'],
                'image_profile': creator.get('image_profile'),
                'followers_count': creator.get('followers_count', 0),
                'engagement_rate': float(creator['engagement_rate']) if creator.get('engagement_rate') else None,
                'niche': creator.get('niche'),
                'pr_wishlist': creator.get('pr_wishlist'),
                'country': creator.get('country')
            })
        
        cursor.close()
        conn.close()
        
        app.logger.info(f"Matched Creators: Found {len(formatted_creators)} creators for categories: {target_categories}")
        
        return jsonify({
            'creators': formatted_creators,
            'count': len(formatted_creators),
            'total_matched': len(formatted_creators),
            'message': f"We found {len(formatted_creators)} creator{'s' if len(formatted_creators) != 1 else ''} who want {', '.join(target_categories[:2])}{'...' if len(target_categories) > 2 else ''}!"
        }), 200
        
    except Exception as e:
        app.logger.error(f"Matched Creators: Error - {str(e)}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/pr-offers/<offer_id>/ready-to-ship', methods=['POST', 'OPTIONS'])
def ready_to_ship_pr_offer(offer_id):
    """Mark PR offer as ready to ship (accepted -> awaiting_shipment)"""
    if request.method == 'OPTIONS':
        response = make_response('', 200)
        response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', '*')
        response.headers['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        return response
        
    try:
        brand_id = session.get('brand_id')
        if not brand_id:
            return jsonify({'error': 'Unauthorized'}), 403
        
        conn = get_db_connection()
        if not conn:
            return jsonify({'error': 'Database connection failed'}), 500
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        
        # Update offer status to awaiting_shipment
        query = '''
            UPDATE pr_offers 
            SET status = 'awaiting_shipment'
            WHERE id = %s AND brand_id = %s AND status = 'accepted'
            RETURNING id, status
        '''
        
        cursor.execute(query, (offer_id, brand_id))
        result = cursor.fetchone()
        
        if not result:
            cursor.close()
            conn.close()
            return jsonify({'error': 'Offer not found or unauthorized'}), 404
        
        conn.commit()
        cursor.close()
        conn.close()
        
        app.logger.info(f"PR Offer {offer_id}: Marked as awaiting shipment by brand {brand_id}")
        
        return jsonify({
            'message': 'Offer marked as ready to ship',
            'offer_id': str(result['id']),
            'status': result['status']
        }), 200
        
    except Exception as e:
        app.logger.error(f"Ready to Ship PR Offer: Error - {str(e)}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/pr-offers/<offer_id>/ship', methods=['POST', 'OPTIONS'])
def ship_pr_offer(offer_id):
    """Mark PR offer as shipped with tracking number"""
    if request.method == 'OPTIONS':
        response = make_response('', 200)
        response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', '*')
        response.headers['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        return response
        
    try:
        brand_id = session.get('brand_id')
        if not brand_id:
            return jsonify({'error': 'Unauthorized'}), 403
            
        data = request.get_json()
        tracking_number = data.get('tracking_number')
        
        if not tracking_number:
            return jsonify({'error': 'Tracking number required'}), 400
        
        conn = get_db_connection()
        if not conn:
            return jsonify({'error': 'Database connection failed'}), 500
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        
        # Update offer status to shipped
        query = '''
            UPDATE pr_offers 
            SET status = 'shipped',
                tracking_number = %s,
                shipped_at = CURRENT_TIMESTAMP
            WHERE id = %s AND brand_id = %s
            RETURNING id, status, shipped_at
        '''
        
        cursor.execute(query, (tracking_number, offer_id, brand_id))
        result = cursor.fetchone()
        
        if not result:
            cursor.close()
            conn.close()
            return jsonify({'error': 'Offer not found or unauthorized'}), 404
        
        conn.commit()
        cursor.close()
        conn.close()
        
        app.logger.info(f"PR Offer {offer_id}: Marked as shipped with tracking {tracking_number}")
        
        return jsonify({
            'message': 'Offer marked as shipped',
            'offer_id': str(result['id']),
            'status': result['status'],
            'shipped_at': result['shipped_at'].isoformat()
        }), 200
        
    except Exception as e:
        app.logger.error(f"Ship PR Offer: Error - {str(e)}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/pr-offers/<offer_id>/complete', methods=['POST', 'OPTIONS'])
def complete_pr_offer(offer_id):
    """Mark PR offer as completed"""
    if request.method == 'OPTIONS':
        response = make_response('', 200)
        response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', '*')
        response.headers['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        return response
        
    try:
        brand_id = session.get('brand_id')
        if not brand_id:
            return jsonify({'error': 'Unauthorized'}), 403
        
        conn = get_db_connection()
        if not conn:
            return jsonify({'error': 'Database connection failed'}), 500
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        
        # Update offer status to completed
        query = '''
            UPDATE pr_offers 
            SET status = 'completed',
                completed_at = CURRENT_TIMESTAMP
            WHERE id = %s AND brand_id = %s
            RETURNING id, status, completed_at
        '''
        
        cursor.execute(query, (offer_id, brand_id))
        result = cursor.fetchone()
        
        if not result:
            cursor.close()
            conn.close()
            return jsonify({'error': 'Offer not found or unauthorized'}), 404
        
        conn.commit()
        cursor.close()
        conn.close()
        
        app.logger.info(f"PR Offer {offer_id}: Marked as completed")
        
        return jsonify({
            'message': 'Offer marked as completed',
            'offer_id': str(result['id']),
            'status': result['status'],
            'completed_at': result['completed_at'].isoformat()
        }), 200
        
    except Exception as e:
        app.logger.error(f"Complete PR Offer: Error - {str(e)}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/creator/pr-offers', methods=['GET', 'OPTIONS'])
def get_creator_pr_offers():
    """Get PR offers for the logged-in creator"""
    if request.method == 'OPTIONS':
        response = make_response('', 200)
        response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', '*')
        response.headers['Access-Control-Allow-Methods'] = 'GET, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        return response
        
    try:
        # Check session for creator user
        user_role = session.get('user_role')
        creator_id = session.get('creator_id')
        
        app.logger.info(f"Creator PR Offers GET: Session check - user_role={user_role}, creator_id={creator_id}")
        
        if not user_role or user_role != 'creator':
            app.logger.warning(f"Creator PR Offers GET: Unauthorized access attempt - user_role={user_role}")
            return jsonify({'error': 'Unauthorized: Creator access required'}), 403
            
        if not creator_id:
            app.logger.warning("Creator PR Offers GET: No creator_id in session")
            return jsonify({'error': 'Creator ID required'}), 400
        
        conn = get_db_connection()
        if not conn:
            app.logger.error("Creator PR Offers GET: Database connection failed")
            return jsonify({'error': 'Database connection failed'}), 500
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        
        # Query pr_offers table for this creator
        query = '''
            SELECT 
                po.id,
                po.brand_id,
                po.creator_id,
                po.offer_title,
                po.products_offered,
                po.products_value,
                po.deliverables_required,
                po.mandatory_requirements,
                po.content_deadline_days,
                po.status,
                po.shipping_address,
                po.tracking_number,
                po.shipped_at,
                po.product_received_at,
                po.content_submitted_at,
                po.content_urls,
                po.created_at,
                po.updated_at,
                po.accepted_at,
                po.declined_at,
                po.declined_reason,
                po.completed_at,
                po.notes,
                b.name AS brand_name,
                b.logo AS brand_logo,
                b.website AS brand_website
            FROM pr_offers po
            LEFT JOIN brands b ON po.brand_id = b.id
            WHERE po.creator_id = %s
            ORDER BY po.created_at DESC
        '''
        
        cursor.execute(query, (creator_id,))
        offers = cursor.fetchall()
        
        # Format the response
        formatted_offers = []
        for offer in offers:
            formatted_offers.append({
                'id': str(offer['id']),
                'brand_id': offer['brand_id'],
                'brand_name': offer.get('brand_name'),
                'brand_logo': offer.get('brand_logo'),
                'brand_website': offer.get('brand_website'),
                'offer_title': offer['offer_title'],
                'products_offered': offer['products_offered'],
                'products_value': float(offer['products_value']) if offer['products_value'] else None,
                'deliverables_required': offer['deliverables_required'],
                'mandatory_requirements': offer.get('mandatory_requirements'),
                'content_deadline_days': offer.get('content_deadline_days'),
                'status': offer['status'],
                'shipping_address': offer.get('shipping_address'),
                'tracking_number': offer.get('tracking_number'),
                'shipped_at': offer['shipped_at'].isoformat() if offer.get('shipped_at') else None,
                'product_received_at': offer['product_received_at'].isoformat() if offer.get('product_received_at') else None,
                'content_submitted_at': offer['content_submitted_at'].isoformat() if offer.get('content_submitted_at') else None,
                'content_urls': offer.get('content_urls', []),
                'created_at': offer['created_at'].isoformat() if offer.get('created_at') else None,
                'updated_at': offer['updated_at'].isoformat() if offer.get('updated_at') else None,
                'accepted_at': offer['accepted_at'].isoformat() if offer.get('accepted_at') else None,
                'declined_at': offer['declined_at'].isoformat() if offer.get('declined_at') else None,
                'declined_reason': offer.get('declined_reason'),
                'completed_at': offer['completed_at'].isoformat() if offer.get('completed_at') else None,
                'notes': offer.get('notes')
            })
        
        cursor.close()
        conn.close()
        
        app.logger.info(f"Creator PR Offers GET: Returned {len(formatted_offers)} offers for creator_id={creator_id}")
        return jsonify(formatted_offers), 200
        
    except Exception as e:
        app.logger.error(f"Creator PR Offers GET: Error fetching offers - {str(e)}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/creator/pr-offers/<offer_id>/accept', methods=['POST', 'OPTIONS'])
def accept_creator_pr_offer(offer_id):
    """Accept a PR offer"""
    if request.method == 'OPTIONS':
        response = make_response('', 200)
        response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', '*')
        response.headers['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        return response
        
    try:
        creator_id = session.get('creator_id')
        if not creator_id:
            return jsonify({'error': 'Unauthorized'}), 403
            
        data = request.get_json()
        shipping_address = data.get('shipping_address')
        
        if not shipping_address:
            return jsonify({'error': 'Shipping address required'}), 400
        
        conn = get_db_connection()
        if not conn:
            return jsonify({'error': 'Database connection failed'}), 500
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        
        # Update offer status to accepted
        query = '''
            UPDATE pr_offers 
            SET status = 'accepted',
                shipping_address = %s,
                accepted_at = CURRENT_TIMESTAMP
            WHERE id = %s AND creator_id = %s
            RETURNING id, status, accepted_at
        '''
        
        cursor.execute(query, (json.dumps(shipping_address), offer_id, creator_id))
        result = cursor.fetchone()
        
        if not result:
            cursor.close()
            conn.close()
            return jsonify({'error': 'Offer not found or unauthorized'}), 404
        
        conn.commit()
        cursor.close()
        conn.close()
        
        app.logger.info(f"PR Offer {offer_id}: Accepted by creator {creator_id}")
        
        return jsonify({
            'message': 'Offer accepted',
            'offer_id': str(result['id']),
            'status': result['status'],
            'accepted_at': result['accepted_at'].isoformat()
        }), 200
        
    except Exception as e:
        app.logger.error(f"Accept PR Offer: Error - {str(e)}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/creator/pr-offers/<offer_id>/decline', methods=['POST', 'OPTIONS'])
def decline_creator_pr_offer(offer_id):
    """Decline a PR offer"""
    if request.method == 'OPTIONS':
        response = make_response('', 200)
        response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', '*')
        response.headers['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        return response
        
    try:
        creator_id = session.get('creator_id')
        if not creator_id:
            return jsonify({'error': 'Unauthorized'}), 403
            
        data = request.get_json()
        decline_reason = data.get('decline_reason', '')
        
        conn = get_db_connection()
        if not conn:
            return jsonify({'error': 'Database connection failed'}), 500
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        
        # Update offer status to declined
        query = '''
            UPDATE pr_offers 
            SET status = 'declined',
                declined_at = CURRENT_TIMESTAMP,
                declined_reason = %s
            WHERE id = %s AND creator_id = %s
            RETURNING id, status, declined_at
        '''
        
        cursor.execute(query, (decline_reason, offer_id, creator_id))
        result = cursor.fetchone()
        
        if not result:
            cursor.close()
            conn.close()
            return jsonify({'error': 'Offer not found or unauthorized'}), 404
        
        conn.commit()
        cursor.close()
        conn.close()
        
        app.logger.info(f"PR Offer {offer_id}: Declined by creator {creator_id}")
        
        return jsonify({
            'message': 'Offer declined',
            'offer_id': str(result['id']),
            'status': result['status'],
            'declined_at': result['declined_at'].isoformat()
        }), 200
        
    except Exception as e:
        app.logger.error(f"Decline PR Offer: Error - {str(e)}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/creator/pr-offers/<offer_id>/confirm-received', methods=['POST', 'OPTIONS'])
def confirm_received_pr_offer(offer_id):
    """Confirm product has been received"""
    if request.method == 'OPTIONS':
        response = make_response('', 200)
        response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', '*')
        response.headers['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        return response
        
    try:
        creator_id = session.get('creator_id')
        if not creator_id:
            return jsonify({'error': 'Unauthorized'}), 403
        
        conn = get_db_connection()
        if not conn:
            return jsonify({'error': 'Database connection failed'}), 500
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        
        # Update offer status to product_received
        query = '''
            UPDATE pr_offers 
            SET status = 'product_received',
                product_received_at = CURRENT_TIMESTAMP
            WHERE id = %s AND creator_id = %s
            RETURNING id, status, product_received_at
        '''
        
        cursor.execute(query, (offer_id, creator_id))
        result = cursor.fetchone()
        
        if not result:
            cursor.close()
            conn.close()
            return jsonify({'error': 'Offer not found or unauthorized'}), 404
        
        conn.commit()
        cursor.close()
        conn.close()
        
        app.logger.info(f"PR Offer {offer_id}: Product received confirmed by creator {creator_id}")
        
        return jsonify({
            'message': 'Product receipt confirmed',
            'offer_id': str(result['id']),
            'status': result['status'],
            'product_received_at': result['product_received_at'].isoformat()
        }), 200
        
    except Exception as e:
        app.logger.error(f"Confirm Received PR Offer: Error - {str(e)}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/creator/pr-offers/<offer_id>/start-content', methods=['POST', 'OPTIONS'])
def start_content_pr_offer(offer_id):
    """Start content creation"""
    if request.method == 'OPTIONS':
        response = make_response('', 200)
        response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', '*')
        response.headers['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        return response
        
    try:
        creator_id = session.get('creator_id')
        if not creator_id:
            return jsonify({'error': 'Unauthorized'}), 403
        
        conn = get_db_connection()
        if not conn:
            return jsonify({'error': 'Database connection failed'}), 500
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        
        # Update offer status to content_in_progress
        query = '''
            UPDATE pr_offers 
            SET status = 'content_in_progress'
            WHERE id = %s AND creator_id = %s AND status = 'product_received'
            RETURNING id, status
        '''
        
        cursor.execute(query, (offer_id, creator_id))
        result = cursor.fetchone()
        
        if not result:
            cursor.close()
            conn.close()
            return jsonify({'error': 'Offer not found or unauthorized'}), 404
        
        conn.commit()
        cursor.close()
        conn.close()
        
        app.logger.info(f"PR Offer {offer_id}: Content creation started by creator {creator_id}")
        
        return jsonify({
            'message': 'Content creation started',
            'offer_id': str(result['id']),
            'status': result['status']
        }), 200
        
    except Exception as e:
        app.logger.error(f"Start Content PR Offer: Error - {str(e)}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/creator/pr-offers/<offer_id>/submit-content', methods=['POST', 'OPTIONS'])
def submit_content_pr_offer(offer_id):
    """Submit content for a PR offer"""
    if request.method == 'OPTIONS':
        response = make_response('', 200)
        response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', '*')
        response.headers['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        return response
        
    try:
        creator_id = session.get('creator_id')
        if not creator_id:
            return jsonify({'error': 'Unauthorized'}), 403
            
        data = request.get_json()
        content_urls = data.get('content_urls', [])
        
        if not content_urls:
            return jsonify({'error': 'At least one content URL required'}), 400
        
        conn = get_db_connection()
        if not conn:
            return jsonify({'error': 'Database connection failed'}), 500
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        
        # Update offer status to content_submitted
        query = '''
            UPDATE pr_offers 
            SET status = 'content_submitted',
                content_urls = %s,
                content_submitted_at = CURRENT_TIMESTAMP
            WHERE id = %s AND creator_id = %s
            RETURNING id, status, content_submitted_at
        '''
        
        cursor.execute(query, (json.dumps(content_urls), offer_id, creator_id))
        result = cursor.fetchone()
        
        if not result:
            cursor.close()
            conn.close()
            return jsonify({'error': 'Offer not found or unauthorized'}), 404
        
        conn.commit()
        cursor.close()
        conn.close()
        
        app.logger.info(f"PR Offer {offer_id}: Content submitted by creator {creator_id}")
        
        return jsonify({
            'message': 'Content submitted successfully',
            'offer_id': str(result['id']),
            'status': result['status'],
            'content_submitted_at': result['content_submitted_at'].isoformat()
        }), 200
        
    except Exception as e:
        app.logger.error(f"Submit Content PR Offer: Error - {str(e)}")
        return jsonify({'error': str(e)}), 500

# Fallback for unmatched routes.
# Crawlers and AI clients probe discovery files on every API host (OAuth metadata before using our public MCP
# connector, ai-catalog.json, ard.json, robots.txt, favicons, WordPress/.env scans). A 404 is the right answer
# (our MCP server needs no sign-in) and isn't an error: those are logged as info so level:error stays for real
# failures. An unknown /api/... path may be our own bug (a frontend calling a removed endpoint): warning.
_PROBE_PREFIXES = ('.well-known/', 'wp-', 'wordpress', '.env', '.git', 'ipfs/', 'cgi-bin', 'phpmyadmin', 'xmlrpc')
_PROBE_FILES = ('robots.txt', 'favicon.ico', 'apple-touch-icon', 'sitemap', 'llms.txt', 'ads.txt', 'security.txt')


def unmatched_route_level(path: str) -> str:
    p = (path or '').lstrip('/').lower()
    if p.startswith(_PROBE_PREFIXES) or any(p.startswith(f) for f in _PROBE_FILES) or '/.well-known/' in p:
        return 'info'
    return 'warning' if p.startswith('api/') else 'info'


@app.route('/<path:path>', methods=['GET', 'POST', 'OPTIONS'])
def catch_all(path):
    level = unmatched_route_level(path)
    getattr(app.logger, level)(f"Unmatched route ({'probe' if level == 'info' else 'api'}): "
                               f"Path=/{path}, Method={request.method}")
    return jsonify({'error': 'Route not found. Check API endpoint.'}), 404

@app.route('/api/verify-email', methods=['GET'])
def verify_email():
    try:
        app.logger.info(f"🟢 Processing /api/verify-email with token: {request.args.get('token')}")
        token = request.args.get('token')
        if not token:
            app.logger.error("🔥 Missing token")
            return jsonify({'error': 'Missing verification token'}), 400

        secret_key = os.getenv('JWT_SECRET_KEY')
        try:
            payload = pyjwt.decode(token, secret_key, algorithms=['HS256'])
            email = payload['sub']
            app.logger.info(f"🟢 Decoded token for email: {email}")
        except pyjwt.exceptions.ExpiredSignatureError:
            app.logger.error("🔥 Token expired")
            return jsonify({'error': 'Verification link has expired'}), 400
        except pyjwt.exceptions.InvalidTokenError:
            app.logger.error("🔥 Invalid token")
            return jsonify({'error': 'Invalid verification token'}), 400

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        cursor.execute("SELECT id, first_name, is_verified, role FROM users WHERE email = %s AND verification_token = %s", (email, token))
        user = cursor.fetchone()
        if not user:
            conn.close()
            app.logger.error("🔥 Invalid or used token")
            return jsonify({'error': 'Invalid or already used token'}), 400
        if user['is_verified']:
            conn.close()
            app.logger.warning("🟡 Email already verified")
            return jsonify({'error': 'Email already verified.'}), 400

        cursor.execute(
            "UPDATE users SET is_verified = %s, verification_token = %s WHERE email = %s",
            (True, None, email)
        )
        conn.commit()

        # Get profile completion data
        username = None
        approval_status = None
        if user['role'] == 'brand':
            cursor.execute("SELECT id FROM brands WHERE user_id = %s", (user['id'],))
            brand = cursor.fetchone()
            brand_id = brand['id'] if brand else None
            creator_id = None
            onboarding_completed = brand is not None
        else:  # creator
            cursor.execute("SELECT id, username, niche, approval_status FROM creators WHERE user_id = %s", (user['id'],))
            creator = cursor.fetchone()
            creator_id = creator['id'] if creator else None
            username = creator['username'] if creator else None
            approval_status = creator.get('approval_status') if creator else None
            brand_id = None
            # v4: onboarding complete requires username AND niche
            onboarding_completed = bool(
                creator and
                creator.get('username') and
                creator.get('niche')
            )

        session['user_id'] = user['id']
        session['user_role'] = user['role']
        session['brand_id'] = brand_id
        session['creator_id'] = creator_id
        session.modified = True

        conn.close()

        # Note: Welcome email is sent after profile completion in /profile/onboarding
        # This ensures the email has complete user data (username, profile URL)

        base_url = os.getenv('BASE_URL', 'https://newcollab.co')

        # Redirect to onboarding if not completed, otherwise waitlist or dashboard
        if (
            not onboarding_completed
            and not (user['role'] == 'creator' and approval_status in ('approved', 'pro_approved', 'rejected'))
        ):
            redirect_url = '/onboarding' if user['role'] == 'creator' else '/brand/onboarding'
        elif user['role'] == 'creator' and approval_status in ('pending', 'rejected'):
            redirect_url = '/creator/waitlist'
        else:
            redirect_url = '/creator/dashboard/matches' if user['role'] == 'creator' else '/brand/dashboard/overview'

        app.logger.info(f"🟢 Email verified for {email}, onboarding_completed={onboarding_completed}, redirecting to: {redirect_url}")

        return jsonify({
            'message': 'Email verified successfully!',
            'user_role': user['role'],
            'user_id': user['id'],
            'brand_id': brand_id,
            'creator_id': creator_id,
            'redirect_url': f'{base_url}{redirect_url}'
        }), 200

    except Exception as e:
        app.logger.error(f"🔥 Verification error: {str(e)}\n{traceback.format_exc()}")
        if 'conn' in locals():
            conn.rollback()
            conn.close()
        return jsonify({'error': 'An unexpected error occurred. Please try again later.'}), 500


@app.route('/api/check-email', methods=['POST'])
def check_email():
    try:
        data = request.get_json()
        email = data.get('email')
        if not email:
            app.logger.error("🔥 Missing email in request")
            return jsonify({"error": "Email is required"}), 400

        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) AS count FROM users WHERE email = %s", (email,))
        result = cursor.fetchone()
        cursor.close()
        conn.close()

        # Safely check if email exists
        exists = result['count'] > 0 if result else False
        app.logger.info(f"🟢 Email check for {email}: {'exists' if exists else 'does not exist'}")
        return jsonify({"exists": exists}), 200
    except Exception as e:
        app.logger.error(f"🔥 Error checking email: {str(e)}")
        if 'cursor' in locals():
            cursor.close()
        if 'conn' in locals():
            conn.close()
        return jsonify({"error": str(e)}), 500

@app.route('/api/check-username', methods=['POST'])
def check_username():
    try:
        data = request.get_json()
        username = data.get('username')
        if not username:
            app.logger.error("🔥 Missing username in request")
            return jsonify({"error": "Username is required"}), 400

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)  # Use RealDictCursor
        cursor.execute("SELECT COUNT(*) AS count FROM creators WHERE username = %s", (username,))
        result = cursor.fetchone()
        cursor.close()
        conn.close()

        # Safely check if username exists
        exists = result['count'] > 0 if result else False
        app.logger.info(f"🟢 Username check for {username}: {'exists' if exists else 'does not exist'}")
        return jsonify({"available": not exists}), 200
    except Exception as e:
        app.logger.error(f"🔥 Error checking username: {str(e)}")
        if 'cursor' in locals():
            cursor.close()
        if 'conn' in locals():
            conn.close()
        return jsonify({"error": str(e)}), 500


@app.route('/success', methods=['GET'])
def registration_success():
    return """
    <html>
        <head><title>Registration Successful</title></head>
        <body>
            <h1>Registration Successful!</h1>
            <p>Your brand has been registered successfully.</p>
            <p>You will be redirected to the dashboard shortly, or <a href="/dashboard">click here</a> to go to the dashboard immediately.</p>
            <script>
                setTimeout(function(){
                    window.location.href = '/dashboard';
                }, 5000); // Redirect after 5 seconds
            </script>
        </body>
    </html>
    """

    
# Route to fetch creator subscription packages (updated for new schema)
@app.route('/creators/<int:creator_id>/subscription-packages', methods=['GET'])
def get_creator_packages(creator_id):
    try:
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        cursor.execute('''
            SELECT id, package_name, deliverables, frequency, description, price, created_at
            FROM creator_subscription_packages 
            WHERE creator_id = %s
        ''', (creator_id,))
        packages = cursor.fetchall()
        print(f"📌 Fetched packages for creator_id {creator_id}: {packages}")
        conn.close()
        return jsonify(packages), 200
    except Exception as e:
        app.logger.error(f"Error fetching packages: {str(e)}")
        return jsonify({"error": str(e)}), 500

@app.route('/create-subscription-package', methods=['POST', 'OPTIONS'])
def create_subscription_package():
    if request.method == 'OPTIONS':
        print(f"📌 Handling OPTIONS request for /create-subscription-package")
        response = jsonify({"message": "CORS preflight successful"})
        response.headers['Access-Control-Allow-Origin'] = 'http://localhost:3000'
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        response.headers['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
        return response, 200

    try:
        creator_id = session.get('creator_id')
        print(f"📌 Creating package with creator_id from session: {creator_id}")
        if not creator_id:
            app.logger.error("Unauthorized: No creator_id in session")
            return jsonify({"error": "Unauthorized: Must be logged in as a creator"}), 403

        data = request.json
        package_name = data.get('package_name')
        deliverables = data.get('deliverables')
        frequency = data.get('frequency')
        description = data.get('description')
        price = data.get('price')

        required_fields = {'package_name': package_name, 'deliverables': deliverables, 'frequency': frequency, 'description': description, 'price': price}
        missing_fields = [field for field, value in required_fields.items() if not value]
        if missing_fields:
            app.logger.error(f"Missing required fields: {missing_fields}")
            return jsonify({"error": f"Missing required fields: {', '.join(missing_fields)}"}), 400

        if not isinstance(deliverables, list) or not all(isinstance(d, dict) and 'type' in d and 'quantity' in d and 'platform' in d for d in deliverables):
            app.logger.error("Invalid deliverables format")
            return jsonify({"error": "Deliverables must be an array of objects with type, quantity, and platform"}), 400

        valid_frequencies = ['monthly', 'quarterly']
        if frequency not in valid_frequencies:
            app.logger.error(f"Invalid frequency: {frequency}")
            return jsonify({"error": f"Invalid frequency. Must be one of: {', '.join(valid_frequencies)}"}), 400

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        cursor.execute('''
            INSERT INTO creator_subscription_packages (creator_id, package_name, deliverables, frequency, description, price, status)
            VALUES (%s, %s, %s::jsonb, %s, %s, %s, 'active') RETURNING id
        ''', (creator_id, package_name, json.dumps(deliverables), frequency, description, price))
        package_id = cursor.fetchone()['id']
        conn.commit()
        app.logger.info(f"Subscription package created: ID {package_id} for creator {creator_id}")
        cursor.close()
        conn.close()
        return jsonify({"message": "Subscription package created", "package_id": package_id}), 201
    except Exception as e:
        app.logger.error(f"Error creating subscription package: {str(e)}")
        return jsonify({"error": str(e)}), 500

@app.route('/my-subscription-packages', methods=['GET'])
def get_my_subscription_packages():
    try:
        creator_id = session.get('creator_id')
        if not creator_id:
            app.logger.error("Unauthorized: No creator_id in session")
            return jsonify({"error": "Unauthorized: Must be logged in as a creator"}), 403

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        cursor.execute('''
            SELECT id, package_name, deliverables, frequency, description, price, created_at, status
            FROM creator_subscription_packages 
            WHERE creator_id = %s
        ''', (creator_id,))
        packages = cursor.fetchall()
        print(f"📌 Fetched my subscription packages for creator_id {creator_id}: {packages}")
        conn.close()
        return jsonify(packages), 200
    except Exception as e:
        app.logger.error(f"Error fetching my subscription packages: {str(e)}")
        return jsonify({"error": str(e)}), 500


@app.route('/subscriptions/<int:package_id>/subscribe', methods=['POST', 'OPTIONS'])
def subscribe_to_package(package_id):
    if request.method == 'OPTIONS':
        response = jsonify({"message": "CORS preflight successful"})
        response.headers['Access-Control-Allow-Origin'] = 'http://localhost:3000'
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        response.headers['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
        return response, 200

    def attempt_paypal_create(payment, retries=3, delay=1):
        for attempt in range(retries):
            try:
                if payment.create():
                    return True
                app.logger.error(f"PayPal creation attempt {attempt + 1} failed: {payment.error}")
            except Exception as e:
                app.logger.error(f"PayPal creation attempt {attempt + 1} exception: {str(e)}")
            if attempt < retries - 1:
                time.sleep(delay)
        return False

    conn = None
    cursor = None
    try:
        brand_id = session.get('brand_id')
        if not brand_id:
            app.logger.error("No brand_id in session")
            return jsonify({"error": "Unauthorized: Must be logged in as a brand"}), 403

        data = request.get_json()
        payment_method = data.get('payment_method', 'stripe').lower()

        if payment_method not in ['stripe', 'paypal']:
            return jsonify({"error": "Payment method must be 'stripe' or 'paypal'"}), 400

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        # Get brand details
        cursor.execute("""
            SELECT b.stripe_customer_id, u.email, u.id AS user_id, b.name AS brand_name
            FROM brands b
            JOIN users u ON b.user_id = u.id
            WHERE b.id = %s
        """, (brand_id,))
        brand = cursor.fetchone()
        if not brand:
            return jsonify({"error": "Brand not found"}), 404

        # Get package details
        cursor.execute("""
            SELECT csp.price, csp.creator_id, csp.package_name, c.user_id AS creator_user_id, c.username AS creator_username
            FROM creator_subscription_packages csp
            JOIN creators c ON csp.creator_id = c.id
            WHERE csp.id = %s
        """, (package_id,))
        package = cursor.fetchone()
        if not package:
            return jsonify({"error": "Package not found"}), 404

        monthly_price = package['price']
        start_date = datetime.datetime.now(timezone.utc)
        end_date = start_date + timedelta(days=30)
        duration_months = 1

        if payment_method == 'stripe':
            if not brand['stripe_customer_id'] or brand['stripe_customer_id'].startswith('cus_<'):
                app.logger.info(f"No valid stripe_customer_id for brand {brand_id}, creating new customer")
                customer = stripe.Customer.create(
                    email=brand['email'] or f"brand_{brand_id}@example.com",
                    metadata={'brand_id': brand_id}
                )
                cursor.execute("UPDATE brands SET stripe_customer_id = %s WHERE id = %s", (customer.id, brand_id))
                conn.commit()
            else:
                try:
                    customer = stripe.Customer.retrieve(brand['stripe_customer_id'])
                except stripe.error.InvalidRequestError as e:
                    if 'No such customer' in str(e):
                        app.logger.warning(f"Invalid or deleted customer {brand['stripe_customer_id']} for brand {brand_id}, creating new one")
                        customer = stripe.Customer.create(
                            email=brand['email'] or f"brand_{brand_id}@example.com",
                            metadata={'brand_id': brand_id}
                        )
                        cursor.execute("UPDATE brands SET stripe_customer_id = %s WHERE id = %s", (customer.id, brand_id))
                        conn.commit()
                    else:
                        raise e

            product = stripe.Product.create(
                name=f"Subscription Package {package_id}",
                metadata={'package_id': package_id}
            )
            price = stripe.Price.create(
                unit_amount=int(monthly_price * 100),
                currency='usd',
                recurring={'interval': 'month'},
                product=product.id
            )

            stripe_subscription = stripe.Subscription.create(
                customer=customer.id,
                items=[{'price': price.id}],
                payment_behavior='default_incomplete',
                metadata={'brand_id': brand_id, 'package_id': package_id},
                expand=['latest_invoice.payment_intent']
            )
            payment_intent = stripe_subscription.latest_invoice.payment_intent
            if not payment_intent:
                return jsonify({"error": "Failed to create payment intent"}), 500

            payment_response = {
                "client_secret": payment_intent.client_secret,
                "payment_intent_id": payment_intent.id,
                "subscription_id": stripe_subscription.id
            }
            transaction_id = payment_intent.id
        else:  # paypal
            formatted_price = "{:.2f}".format(float(monthly_price))
            payment = paypalrestsdk.BillingPlan({
                "name": f"Package {package_id} Subscription",
                "description": f"Monthly €{formatted_price} subscription",
                "type": "INFINITE",
                "payment_definitions": [{
                    "name": f"Monthly Package {package_id}",
                    "type": "REGULAR",
                    "frequency": "MONTH",
                    "frequency_interval": "1",
                    "cycles": "0",
                    "amount": {"value": formatted_price, "currency": "EUR"}
                }],
                "merchant_preferences": {
                    "return_url": "http://localhost:3000/payment-success",
                    "cancel_url": "http://localhost:3000/payment-failed",
                    "auto_bill_amount": "YES"
                }
            })
            app.logger.debug(f"Creating PayPal billing plan: {payment.to_dict()}")
            if not attempt_paypal_create(payment):
                app.logger.error(f"PayPal billing plan creation failed after retries: {payment.error}")
                return jsonify({"error": payment.error or "Failed to create billing plan"}), 400

            if not payment.activate():
                app.logger.error(f"PayPal billing plan activation failed: {payment.error}")
                return jsonify({"error": "Failed to activate billing plan"}), 400
            app.logger.debug(f"PayPal billing plan activated: {payment.id}")

            paypal_start_date = (datetime.datetime.now(timezone.utc) + timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M:%SZ')
            agreement = paypalrestsdk.BillingAgreement({
                "name": f"Package {package_id} Subscription",
                "description": f"Monthly €{formatted_price}",
                "start_date": paypal_start_date,
                "plan": {"id": payment.id},
                "payer": {"payment_method": "paypal"}
            })
            app.logger.debug(f"Creating PayPal billing agreement: {agreement.to_dict()}")
            if not attempt_paypal_create(agreement):
                app.logger.error(f"PayPal billing agreement creation failed after retries: {agreement.error}")
                return jsonify({"error": agreement.error or "Failed to create billing agreement"}), 400
            approval_url = next(link.href for link in agreement.links if link.rel == "approval_url")
            token = approval_url.split('token=')[1] if 'token=' in approval_url else None
            payment_response = {
                "agreement_id": agreement.id,
                "approval_url": approval_url,
                "subscription_id": None
            }
            transaction_id = agreement.id
            session['pending_agreement_id'] = agreement.id
            session['pending_subscription_id'] = None
            session['paypal_token'] = token

        # Insert subscription
        cursor.execute('''
            INSERT INTO brand_subscriptions (
                package_id, brand_id, start_date, end_date, duration_months, status, 
                total_cost, transaction_id, payment_method, updated_at
            )
            VALUES (%s, %s, %s, %s, %s, 'pending', %s, %s, %s, NOW())
            RETURNING id
        ''', (
            package_id, brand_id, start_date, end_date, duration_months, monthly_price, 
            transaction_id, payment_method
        ))
        sub_id = cursor.fetchone()['id']
        payment_response['subscription_id'] = sub_id
        session['pending_subscription_id'] = sub_id

        # Insert payment record
        cursor.execute('''
            INSERT INTO subscription_payments (
                subscription_id, amount, payment_intent_id, status, period_start, period_end, created_at
            )
            VALUES (%s, %s, %s, 'held', %s, %s, NOW())
        ''', (
            sub_id, monthly_price, transaction_id, start_date, end_date
        ))

        # Trigger notifications
        notification_data = {
            'subscription_id': sub_id,
            'package_name': package['package_name'],
            'brand_name': brand['brand_name'],
            'creator_username': package['creator_username'],
            'amount': float(monthly_price)
        }

        # Notify brand
        create_notification(
            user_id=brand['user_id'],
            user_role='brand',
            event_type='SUBSCRIPTION_INITIATED',
            data=notification_data,
            should_send_email=True
        )

        # Notify creator
        create_notification(
            user_id=package['creator_user_id'],
            user_role='creator',
            event_type='SUBSCRIPTION_INITIATED',
            data=notification_data,
            should_send_email=True
        )

        conn.commit()
        app.logger.info(f"Subscription {sub_id} initiated for package {package_id}, payment_method: {payment_method}")
        return jsonify({
            "message": "Subscription initiated",
            "subscription_id": sub_id,
            "payment": payment_response
        }), 201

    except Exception as e:
        app.logger.error(f"Error subscribing to package {package_id}: {str(e)}")
        if 'conn' in locals():
            conn.rollback()
        return jsonify({"error": str(e)}), 500

    finally:
        if cursor:
            cursor.close()
        if conn and not conn.closed:
            conn.close()

@app.route('/subscriptions/<int:subscription_id>/approve-deliverables', methods=['POST', 'OPTIONS'])
def approve_subscription_deliverables(subscription_id):
    if request.method == 'OPTIONS':
        response = jsonify({"message": "CORS preflight successful"})
        response.headers['Access-Control-Allow-Origin'] = 'http://localhost:3000'
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        response.headers['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
        return response, 200

    conn = None
    cursor = None
    try:
        brand_id = session.get('brand_id')
        if not brand_id:
            app.logger.error("No brand_id in session")
            return jsonify({"error": "Unauthorized"}), 403

        data = request.get_json()
        deliverable_ids = data.get('deliverable_ids', [])

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        # Get subscription and package details
        cursor.execute('''
            SELECT bs.id, bs.status, bs.payment_method, bs.total_cost, csp.package_name,
                   c.user_id AS creator_user_id, c.username AS creator_username,
                   b.user_id AS brand_user_id, b.name AS brand_name
            FROM brand_subscriptions bs
            JOIN creator_subscription_packages csp ON bs.package_id = csp.id
            JOIN creators c ON csp.creator_id = c.id
            JOIN brands b ON bs.brand_id = b.id
            WHERE bs.id = %s AND bs.brand_id = %s
        ''', (subscription_id, brand_id))
        subscription = cursor.fetchone()
        if not subscription:
            return jsonify({"error": "Subscription not found"}), 404

        cursor.execute('''
            SELECT id, payment_intent_id, status, amount
            FROM subscription_payments
            WHERE subscription_id = %s AND status = 'held'
            ORDER BY created_at ASC
            LIMIT 1
        ''', (subscription_id,))
        payment = cursor.fetchone()

        if not payment:
            return jsonify({"error": "No held payment found"}), 404

        if subscription['payment_method'] == 'stripe':
            intent = stripe.PaymentIntent.capture(payment['payment_intent_id'])
            if intent.status != 'succeeded':
                conn.rollback()
                return jsonify({"error": "Failed to capture payment"}), 400
        # PayPal capture would go here if implemented

        cursor.execute('''
            UPDATE subscription_payments
            SET status = 'completed',
                released_at = NOW()
            WHERE id = %s
        ''', (payment['id'],))

        if subscription['status'] == 'pending':
            cursor.execute('''
                UPDATE brand_subscriptions
                SET status = 'active',
                    updated_at = NOW()
                WHERE id = %s
            ''', (subscription_id,))

        # Trigger notifications
        notification_data = {
            'subscription_id': subscription_id,
            'package_name': subscription['package_name'],
            'brand_name': subscription['brand_name'],
            'creator_username': subscription['creator_username'],
            'amount': float(payment['amount'])
        }

        # Notify brand
        create_notification(
            user_id=subscription['brand_user_id'],
            user_role='brand',
            event_type='DELIVERABLES_APPROVED',
            data=notification_data,
            should_send_email=True
        )

        # Notify creator
        create_notification(
            user_id=subscription['creator_user_id'],
            user_role='creator',
            event_type='DELIVERABLES_APPROVED',
            data=notification_data,
            should_send_email=True
        )

        conn.commit()
        app.logger.info(f"Deliverables approved for subscription {subscription_id}, payment {payment['id']} released")
        return jsonify({"message": "Deliverables approved, payment released"}), 200

    except Exception as e:
        app.logger.error(f"Error approving deliverables for subscription {subscription_id}: {str(e)}")
        if 'conn' in locals():
            conn.rollback()
        return jsonify({"error": str(e)}), 500

    finally:
        if cursor:
            cursor.close()
        if conn and not conn.closed:
            conn.close()

@app.route('/subscriptions/<int:subscription_id>/complete-payment', methods=['POST', 'OPTIONS'])
def complete_subscription_payment(subscription_id):
    if request.method == 'OPTIONS':
        response = jsonify({"message": "CORS preflight successful"})
        response.headers['Access-Control-Allow-Origin'] = 'http://localhost:3000'
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        response.headers['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
        return response, 200

    conn = None
    cursor = None
    try:
        brand_id = session.get('brand_id')
        if not brand_id:
            app.logger.error("No brand_id in session")
            return jsonify({"error": "Unauthorized"}), 403

        data = request.get_json()
        payment_intent_id = data.get('payment_intent_id')
        paypal_payment_id = data.get('paypal_payment_id')
        payer_id = data.get('payer_id')

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        # Get subscription and package details
        cursor.execute('''
            SELECT bs.id, bs.brand_id, bs.total_cost, bs.status, bs.transaction_id, bs.payment_method,
                   csp.package_name, c.user_id AS creator_user_id, c.username AS creator_username,
                   b.user_id AS brand_user_id, b.name AS brand_name
            FROM brand_subscriptions bs
            JOIN creator_subscription_packages csp ON bs.package_id = csp.id
            JOIN creators c ON csp.creator_id = c.id
            JOIN brands b ON bs.brand_id = b.id
            WHERE bs.id = %s AND bs.brand_id = %s
        ''', (subscription_id, brand_id))
        subscription = cursor.fetchone()

        if not subscription:
            conn.rollback()
            return jsonify({"error": "Subscription not found"}), 404

        if subscription['status'] == 'active':
            conn.rollback()
            return jsonify({"message": "Subscription already active"}), 200
        if subscription['status'] != 'pending':
            conn.rollback()
            return jsonify({"error": f"Subscription not pending, current status: {subscription['status']}"}), 400

        transaction_id = None
        if payment_intent_id:
            intent = stripe.PaymentIntent.retrieve(payment_intent_id)
            if intent.status != 'succeeded':
                conn.rollback()
                return jsonify({"error": "Stripe payment not successful"}), 400
            if intent.amount != int(subscription['total_cost'] * 100):
                conn.rollback()
                return jsonify({"error": "Payment amount mismatch"}), 400
            transaction_id = payment_intent_id
        elif paypal_payment_id and payer_id:
            payment = paypalrestsdk.Payment.find(paypal_payment_id)
            if payment.state == "approved":
                transaction_id = paypal_payment_id
            elif payment.execute({"payer_id": payer_id}):
                transaction_id = paypal_payment_id
            else:
                conn.rollback()
                return jsonify({"error": f"PayPal execution failed: {payment.error.get('message')}"}), 400
        else:
            conn.rollback()
            return jsonify({"error": "Payment details required"}), 400

        cursor.execute('''
            UPDATE subscription_payments
            SET payment_intent_id = %s,
                status = 'completed'
            WHERE subscription_id = %s AND status = 'held'
        ''', (transaction_id, subscription_id))

        cursor.execute('''
            UPDATE brand_subscriptions
            SET status = 'active',
                transaction_id = %s,
                updated_at = NOW()
            WHERE id = %s
        ''', (transaction_id, subscription_id))

        # Trigger notifications
        notification_data = {
            'subscription_id': subscription_id,
            'package_name': subscription['package_name'],
            'brand_name': subscription['brand_name'],
            'creator_username': subscription['creator_username'],
            'amount': float(subscription['total_cost'])
        }

        # Notify brand
        create_notification(
            user_id=subscription['brand_user_id'],
            user_role='brand',
            event_type='PAYMENT_COMPLETED',
            data=notification_data,
            should_send_email=True
        )

        # Notify creator
        create_notification(
            user_id=subscription['creator_user_id'],
            user_role='creator',
            event_type='PAYMENT_COMPLETED',
            data=notification_data,
            should_send_email=True
        )

        conn.commit()
        app.logger.info(f"Subscription {subscription_id} activated with transaction_id={transaction_id}")
        return jsonify({"message": "Payment completed and subscription activated", "subscription_id": subscription_id}), 200

    except Exception as e:
        app.logger.error(f"Error completing subscription payment for subscription {subscription_id}: {str(e)}")
        if 'conn' in locals():
            conn.rollback()
        return jsonify({"error": str(e)}), 500

    finally:
        if cursor:
            cursor.close()
        if conn and not conn.closed:
            conn.close()

@app.route('/payment-success', methods=['GET'])
def payment_success():
    try:
        agreement_id = session.get('pending_agreement_id')
        subscription_id = session.get('pending_subscription_id')
        brand_id = session.get('brand_id')
        payment_id = request.args.get('paymentId')
        payer_id = request.args.get('PayerID')
        token = request.args.get('token')

        app.logger.debug(f"Payment success params: agreement_id={agreement_id}, subscription_id={subscription_id}, brand_id={brand_id}, payment_id={payment_id}, payer_id={payer_id}, token={token}")

        if not all([agreement_id, subscription_id, brand_id, payer_id]):
            app.logger.error(f"Missing required parameters")
            return jsonify({"error": "Missing payment parameters"}), 400

        # Execute the billing agreement
        agreement = paypalrestsdk.BillingAgreement.find(agreement_id)
        app.logger.debug(f"Executing PayPal billing agreement: {agreement_id} with payer_id: {payer_id}")
        execution_result = agreement.execute({"payer_id": payer_id})
        if not execution_result:
            app.logger.error(f"PayPal billing agreement execution failed: {agreement.error}")
            return jsonify({"error": agreement.error or "Failed to execute agreement"}), 400

        app.logger.debug(f"PayPal execution response: {execution_result}")

        # Update subscription
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        cursor.execute('''
            UPDATE brand_subscriptions
            SET status = 'active',
                transaction_id = %s,
                updated_at = NOW()
            WHERE id = %s AND brand_id = %s
        ''', (agreement_id, subscription_id, brand_id))

        cursor.execute('''
            UPDATE subscription_payments
            SET status = 'completed',
                payment_intent_id = %s,
                updated_at = NOW()
            WHERE subscription_id = %s AND status = 'held'
        ''', (agreement_id, subscription_id))

        if cursor.rowcount == 0:
            app.logger.warning(f"No payment record updated for subscription {subscription_id}")

        conn.commit()
        cursor.close()
        conn.close()

        # Clear session
        session.pop('pending_agreement_id', None)
        session.pop('pending_subscription_id', None)
        session.pop('paypal_token', None)

        app.logger.info(f"PayPal billing agreement {agreement_id} executed for subscription {subscription_id}")
        return jsonify({"message": "Payment completed successfully", "subscription_id": subscription_id}), 200
    except Exception as e:
        app.logger.error(f"Error in payment success: {str(e)}")
        if 'conn' in locals():
            conn.close()
        return jsonify({"error": str(e)}), 500

@app.route('/payment-failed', methods=['GET'])
def payment_failed():
    try:
        agreement_id = session.pop('pending_agreement_id', None)
        subscription_id = session.pop('pending_subscription_id', None)
        app.logger.warning(f"Payment failed for agreement_id={agreement_id}, subscription_id={subscription_id}")
        return jsonify({"error": "Payment was cancelled or failed"}), 400
    except Exception as e:
        app.logger.error(f"Error in payment failed: {str(e)}")
        return jsonify({"error": str(e)}), 500

@app.route('/subscriptions/<int:subscription_id>/confirm-content', methods=['POST', 'OPTIONS'])
def confirm_subscription_content(subscription_id):
    if request.method == 'OPTIONS':
        response = jsonify({"message": "CORS preflight successful"})
        response.headers['Access-Control-Allow-Origin'] = 'http://localhost:3000'
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        response.headers['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
        return response, 200

    try:
        brand_id = session.get('brand_id')
        if not brand_id:
            return jsonify({"error": "Unauthorized"}), 403

        data = request.get_json()
        deliverable_ids = data.get('deliverable_ids', [])

        with get_db_connection() as conn:
            conn.autocommit = False
            cursor = conn.cursor(cursor_factory=RealDictCursor)

            cursor.execute('''
                SELECT id, status
                FROM brand_subscriptions WHERE id = %s AND brand_id = %s
            ''', (subscription_id, brand_id))
            subscription = cursor.fetchone()
            if not subscription:
                conn.rollback()
                return jsonify({"error": "Subscription not found"}), 404

            if subscription['status'] != 'active':
                conn.rollback()
                return jsonify({"error": "Subscription must be active to confirm content"}), 400

            # Update deliverables to Delivered
            if deliverable_ids:
                cursor.execute('''
                    UPDATE subscription_deliverables
                    SET status = 'Delivered',
                        delivered_at = NOW(),
                        updated_at = NOW()
                    WHERE subscription_id = %s AND id = ANY(%s)
                ''', (subscription_id, deliverable_ids))

            # Check if all deliverables are delivered
            cursor.execute('''
                SELECT COUNT(*) AS total, SUM(CASE WHEN status = 'Delivered' THEN 1 ELSE 0 END) AS delivered
                FROM subscription_deliverables
                WHERE subscription_id = %s
            ''', (subscription_id,))
            deliverable_status = cursor.fetchone()
            if deliverable_status['total'] == deliverable_status['delivered']:
                cursor.execute('''
                    UPDATE brand_subscriptions
                    SET updated_at = NOW()
                    WHERE id = %s
                ''', (subscription_id,))

            conn.commit()
            app.logger.info(f"Content confirmed for subscription {subscription_id}, deliverables: {deliverable_ids}")
            return jsonify({"message": "Content confirmed successfully"}), 200
    except Exception as e:
        app.logger.error(f"Error confirming subscription content: {str(e)}")
        conn.rollback()
        return jsonify({"error": str(e)}), 500


def send_tiktok_subscribe_event(email, value, currency='USD'):
    """
    Send a Subscribe event to TikTok's Conversions API.

    Args:
        email (str): Customer email address
        value (float): Subscription value/amount
        currency (str): Currency code (default: USD)

    Returns:
        dict: Response from TikTok API or error dict
    """
    if not TIKTOK_ACCESS_TOKEN:
        app.logger.warning('TikTok Access Token not configured. Skipping conversion tracking.')
        return {'error': 'TIKTOK_ACCESS_TOKEN not set'}

    try:
        # Hash the email using SHA-256 (required by TikTok for privacy)
        email_hash = hashlib.sha256(email.lower().strip().encode()).hexdigest()

        # Prepare the event payload
        payload = {
            'pixel_code': TIKTOK_PIXEL_ID,
            'event': 'Subscribe',
            'event_id': str(uuid.uuid4()),  # Unique event ID for deduplication
            'timestamp': None,  # TikTok will use server time if not provided
            'context': {
                'user': {
                    'email': email_hash
                },
                'ad': {},
                'page': {}
            },
            'properties': {
                'value': float(value),
                'currency': currency
            }
        }

        # Send the event to TikTok
        headers = {
            'Access-Token': TIKTOK_ACCESS_TOKEN,
            'Content-Type': 'application/json'
        }

        response = requests.post(
            TIKTOK_EVENTS_API_URL,
            headers=headers,
            json=payload,
            timeout=10
        )

        # Log the response
        if response.status_code == 200:
            app.logger.info(f'TikTok Subscribe event sent successfully for {email}')
            return response.json()
        else:
            app.logger.error(
                f'TikTok API error: {response.status_code} - {response.text}'
            )
            return {'error': response.text, 'status_code': response.status_code}

    except Exception as e:
        app.logger.error(f'Failed to send TikTok event: {str(e)}')
        return {'error': str(e)}


@app.route('/webhook/stripe', methods=['POST'])
def stripe_webhook():
    payload = request.get_data(as_text=True)
    sig_header = request.headers.get('Stripe-Signature')

    try:
        event = stripe.Webhook.construct_event(
            payload, sig_header, '<your_webhook_secret>'
        )
    except ValueError as e:
        return jsonify({"error": "Invalid payload"}), 400
    except stripe.error.SignatureVerificationError as e:
        return jsonify({"error": "Invalid signature"}), 400

    if event['type'] == 'invoice.payment_succeeded':
        invoice = event['data']['object']
        subscription_id = invoice['subscription']
        amount = invoice['amount_paid'] / 100.0
        payment_intent_id = invoice['payment_intent']

        app.logger.info(f"Received invoice.payment_succeeded for Stripe subscription {subscription_id}, payment_intent {payment_intent_id}")

        with get_db_connection() as conn:
            conn.autocommit = False
            cursor = conn.cursor(cursor_factory=RealDictCursor)

            # Find subscription and customer email by transaction_id (payment_intent_id)
            cursor.execute('''
                SELECT bs.id, bs.end_date, bs.brand_id, u.email
                FROM brand_subscriptions bs
                JOIN brands b ON bs.brand_id = b.id
                JOIN users u ON b.user_id = u.id
                WHERE bs.transaction_id = %s AND bs.payment_method = 'stripe'
            ''', (payment_intent_id,))
            subscription = cursor.fetchone()
            if not subscription:
                app.logger.warning(f"No subscription found for payment_intent {payment_intent_id}")
                conn.rollback()
                return jsonify({"error": "Subscription not found"}), 404

            period_start = datetime.now()
            period_end = period_start + timedelta(days=30)
            cursor.execute('''
                INSERT INTO subscription_payments (
                    subscription_id, amount, payment_intent_id, status, period_start, period_end, created_at
                )
                VALUES (%s, %s, %s, 'held', %s, %s, NOW())
            ''', (subscription['id'], amount, payment_intent_id, period_start, period_end))

            cursor.execute('''
                UPDATE brand_subscriptions
                SET end_date = %s,
                    updated_at = NOW()
                WHERE id = %s
            ''', (period_end, subscription['id']))

            conn.commit()

            # Track subscription conversion in TikTok pixel (server-side)
            if subscription.get('email'):
                currency = invoice.get('currency', 'usd').upper()
                send_tiktok_subscribe_event(
                    email=subscription['email'],
                    value=amount,
                    currency=currency
                )

    return jsonify({"status": "success"}), 200

@app.route('/brand/subscriptions', methods=['GET'])
def get_brand_subscriptions():
    try:
        brand_id = session.get('brand_id')
        if not brand_id:
            return jsonify({"error": "Unauthorized"}), 403

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        cursor.execute('''
            SELECT bs.id, bs.package_id, bs.start_date, bs.end_date, bs.status, bs.total_cost, bs.duration_months,
                   csp.package_name, csp.creator_id, c.username AS creator_name,
                   (SELECT MAX(updated_at) FROM subscription_deliverables sd WHERE sd.subscription_id = bs.id) AS updated_at
            FROM brand_subscriptions bs
            JOIN creator_subscription_packages csp ON bs.package_id = csp.id
            JOIN creators c ON csp.creator_id = c.id
            WHERE bs.brand_id = %s
        ''', (brand_id,))
        subscriptions = cursor.fetchall()

        conn.close()
        return jsonify(subscriptions), 200
    except Exception as e:
        app.logger.error(f"Error fetching brand subscriptions: {str(e)}")
        return jsonify({"error": str(e)}), 500

@app.route('/subscriptions/<int:subscription_id>/cancel', methods=['PUT'])
def cancel_subscription(subscription_id):
    try:
        brand_id = session.get('brand_id')
        if not brand_id:
            return jsonify({"error": "Unauthorized"}), 403

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        cursor.execute('''
            UPDATE brand_subscriptions 
            SET status = 'canceled', end_date = NOW()
            WHERE id = %s AND brand_id = %s AND status = 'active'
            RETURNING id
        ''', (subscription_id, brand_id))
        result = cursor.fetchone()
        conn.commit()
        conn.close()
        if not result:
            return jsonify({"error": "Subscription not found or already canceled"}), 404
        return jsonify({"message": "Subscription canceled"}), 200
    except Exception as e:
        app.logger.error(f"Error canceling subscription: {str(e)}")
        return jsonify({"error": str(e)}), 500


@app.route('/messages/subscription/<int:subscription_id>', methods=['GET'])
def get_subscription_messages(subscription_id):
    try:
        brand_id = session.get('brand_id')
        creator_id = session.get('creator_id')
        
        if not brand_id and not creator_id:
            return jsonify({"error": "Unauthorized: No valid session"}), 403

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        
        # Fetch subscription details
        cursor.execute('''
            SELECT bs.brand_id, csp.creator_id
            FROM brand_subscriptions bs
            JOIN creator_subscription_packages csp ON bs.package_id = csp.id
            WHERE bs.id = %s AND bs.status = 'active'
        ''', (subscription_id,))
        subscription = cursor.fetchone()
        
        if not subscription:
            return jsonify({"error": "Subscription not found"}), 404

        # Authorization check
        if (brand_id and subscription['brand_id'] != brand_id) or (creator_id and subscription['creator_id'] != creator_id):
            return jsonify({"error": "Unauthorized: You do not have access to this subscription"}), 403

        # Fetch messages
        cursor.execute('''
            SELECT id, sender_type, message, created_at
            FROM messages 
            WHERE subscription_id = %s 
            ORDER BY created_at ASC
        ''', (subscription_id,))
        messages = cursor.fetchall()
        
        conn.close()
        return jsonify(messages), 200
    except Exception as e:
        app.logger.error(f"Error fetching subscription messages: {str(e)}")
        return jsonify({"error": str(e)}), 500

@app.route('/messages/subscription/<int:subscription_id>', methods=['POST'])
def send_subscription_message(subscription_id):
    try:
        brand_id = session.get('brand_id')
        creator_id = session.get('creator_id')
        
        if not brand_id and not creator_id:
            return jsonify({"error": "Unauthorized: No valid session"}), 403

        data = request.get_json()
        message_text = data.get('message')
        sender_type = data.get('sender_type')

        if not message_text or not sender_type:
            return jsonify({"error": "Message and sender_type are required"}), 400

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        
        cursor.execute(
            '''
            SELECT bs.brand_id, csp.creator_id
            FROM brand_subscriptions bs
            JOIN creator_subscription_packages csp ON bs.package_id = csp.id
            WHERE bs.id = %s AND bs.status = 'active'
            ''',
            (subscription_id,)
        )
        subscription = cursor.fetchone()
        
        if not subscription:
            return jsonify({"error": "Subscription not found"}), 404

        if (brand_id and subscription['brand_id'] != brand_id) or (creator_id and subscription['creator_id'] != creator_id):
            return jsonify({"error": "Unauthorized: You do not have access to this subscription"}), 403

        cursor.execute(
            '''
            INSERT INTO messages (subscription_id, sender_type, message, created_at)
            VALUES (%s, %s, %s, NOW())
            RETURNING id, sender_type, message, created_at
            ''',
            (subscription_id, sender_type, message_text)
        )
        new_message = cursor.fetchone()
        
        # Notify recipient via email (no badge notification for NEW_MESSAGE)
        recipient_id = subscription['brand_id'] if sender_type == 'creator' else subscription['creator_id']
        recipient_role = 'brand' if sender_type == 'creator' else 'creator'
        cursor.execute('SELECT username FROM creators WHERE id = %s', (subscription['creator_id'],))
        creator = cursor.fetchone()
        cursor.execute('SELECT name FROM brands WHERE id = %s', (subscription['brand_id'],))
        brand = cursor.fetchone()

        sender_name = creator['username'] if sender_type == 'creator' else brand['name']
        if recipient_role == 'creator':
            cursor.execute('SELECT user_id FROM creators WHERE id = %s', (recipient_id,))
        else:
            cursor.execute('SELECT user_id FROM brands WHERE id = %s', (recipient_id,))
        recipient = cursor.fetchone()
        if recipient:
            create_notification(
                user_id=recipient['user_id'],
                user_role=recipient_role,
                event_type='NEW_MESSAGE',
                message=f"New message from {sender_name}: {message_text}",
                data={'subscription_id': subscription_id, 'message_id': new_message['id']},
                should_send_email=True
            )

        conn.commit()
        conn.close()
        return jsonify(new_message), 201
    except Exception as e:
        app.logger.error(f"Error sending subscription message: {str(e)}")
        return jsonify({"error": str(e)}), 500

@app.route('/submit-content/subscription/<int:subscription_id>', methods=['POST'])
def submit_subscription_content(subscription_id):
    try:
        creator_id = session.get('creator_id')
        if not creator_id:
            return jsonify({"error": "Unauthorized"}), 403

        deliverable_ids = request.form.get('deliverable_ids')  # JSON string of indices
        content_link = request.form.get('content_link')
        submission_notes = request.form.get('submission_notes', '')
        file = request.files.get('file')

        if not deliverable_ids:
            return jsonify({"error": "No deliverables selected"}), 400

        deliverable_indices = json.loads(deliverable_ids)
        if not isinstance(deliverable_indices, list) or not deliverable_indices:
            return jsonify({"error": "Invalid deliverable IDs"}), 400

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        # Verify subscription and get base deliverables
        cursor.execute('''
            SELECT bs.id, csp.deliverables
            FROM brand_subscriptions bs
            JOIN creator_subscription_packages csp ON bs.package_id = csp.id
            WHERE bs.id = %s AND csp.creator_id = %s AND bs.status IN ('pending', 'active')
        ''', (subscription_id, creator_id))
        subscription = cursor.fetchone()
        if not subscription:
            conn.close()
            app.logger.warning(f"Subscription {subscription_id} not found or unauthorized for creator {creator_id}")
            return jsonify({"error": "Subscription not found or unauthorized"}), 404

        base_deliverables = subscription['deliverables']
        if not isinstance(base_deliverables, list):
            conn.close()
            return jsonify({"error": "Invalid deliverables data"}), 500

        # Validate indices
        valid_indices = set(range(len(base_deliverables)))
        if not all(isinstance(i, int) and i in valid_indices for i in deliverable_indices):
            conn.close()
            return jsonify({"error": "Invalid deliverable indices"}), 400

        file_url = None
        if file and allowed_file(file.filename):
            file_url = upload_file_to_supabase(file, "creators")

        # Process each selected deliverable
        for index in deliverable_indices:
            deliverable = base_deliverables[index]
            # Count existing submissions for this deliverable
            cursor.execute('''
                SELECT COALESCE(MAX(submission_index), -1) + 1 AS next_index
                FROM subscription_deliverables
                WHERE subscription_id = %s AND type = %s AND platform = %s
            ''', (subscription_id, deliverable['type'], deliverable['platform']))
            next_index = cursor.fetchone()['next_index']

            # Check if quantity limit is reached
            if next_index >= deliverable['quantity']:
                continue  # Skip if all units are submitted

            # Insert new submission
            cursor.execute('''
                INSERT INTO subscription_deliverables (
                    subscription_id, creator_id, type, platform, quantity, status, 
                    content_link, file_url, submission_notes, submitted_at, updated_at, submission_index
                )
                VALUES (%s, %s, %s, %s, %s, 'Submitted', %s, %s, %s, NOW(), NOW(), %s)
            ''', (
                subscription_id, creator_id, deliverable['type'], deliverable['platform'],
                deliverable['quantity'], content_link, file_url, submission_notes, next_index
            ))

        conn.commit()
        conn.close()
        app.logger.info(f"Content submitted for subscription {subscription_id} by creator {creator_id}")
        return jsonify({"message": "Deliverables submitted successfully"}), 200
    except Exception as e:
        app.logger.error(f"Error submitting subscription content: {str(e)}")
        if 'conn' in locals():
            conn.close()
        return jsonify({"error": str(e)}), 500


@app.route('/subscriptions/<int:subscription_id>/deliverables', methods=['GET'])
def get_subscription_deliverables(subscription_id):
    try:
        user_role = session.get('user_role')
        creator_id = session.get('creator_id')
        brand_id = session.get('brand_id')

        app.logger.debug(f"User role: {user_role}, Creator ID: {creator_id}, Brand ID: {brand_id}")

        if not user_role or (user_role == 'creator' and not creator_id) or (user_role == 'brand' and not brand_id):
            return jsonify({"error": "Unauthorized"}), 403

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        # Fetch base deliverables from creator_subscription_packages
        cursor.execute('''
            SELECT csp.deliverables
            FROM brand_subscriptions bs
            JOIN creator_subscription_packages csp ON bs.package_id = csp.id
            WHERE bs.id = %s AND (csp.creator_id = %s OR bs.brand_id = %s)
        ''', (subscription_id, creator_id or 0, brand_id or 0))
        result = cursor.fetchone()
        if not result or not result['deliverables']:
            app.logger.debug(f"No deliverables found for subscription {subscription_id}")
            conn.close()
            return jsonify([]), 200

        base_deliverables = result['deliverables']
        app.logger.debug(f"Base deliverables: {base_deliverables}")

        # Fetch submitted deliverables based on user role
        if user_role == 'creator':
            cursor.execute('''
                SELECT type, platform, quantity, status, content_link, file_url, 
                       submission_notes, revision_notes, delivered_at, submission_index
                FROM subscription_deliverables
                WHERE subscription_id = %s AND creator_id = %s
                ORDER BY submission_index
            ''', (subscription_id, creator_id))
        else:  # user_role == 'brand'
            cursor.execute('''
                SELECT sd.type, sd.platform, sd.quantity, sd.status, sd.content_link, sd.file_url, 
                       sd.submission_notes, sd.revision_notes, sd.delivered_at, sd.submission_index
                FROM subscription_deliverables sd
                JOIN brand_subscriptions bs ON sd.subscription_id = bs.id
                WHERE sd.subscription_id = %s AND bs.brand_id = %s
                ORDER BY sd.submission_index
            ''', (subscription_id, brand_id))

        submitted = cursor.fetchall()
        app.logger.debug(f"Submitted deliverables: {submitted}")

        # Aggregate submissions by type and platform
        deliverable_status = {}
        for d in submitted:
            key = (d['type'], d['platform'])
            if key not in deliverable_status:
                deliverable_status[key] = []
            deliverable_status[key].append(d)

        # Build response with remaining quantities
        deliverables = []
        for i, base in enumerate(base_deliverables):
            key = (base['type'], base['platform'])
            submitted_list = deliverable_status.get(key, [])
            total_submitted = len(submitted_list)
            remaining = base['quantity'] - total_submitted
            status = "Delivered" if remaining <= 0 else ("Submitted" if total_submitted > 0 else "Pending")
            deliverables.append({
                "index": i,
                "type": base['type'],
                "platform": base['platform'],
                "quantity": base['quantity'],
                "submitted": total_submitted,
                "remaining": max(0, remaining),
                "status": status,
                "submissions": submitted_list  # Include all submission details
            })

        conn.close()
        return jsonify(deliverables), 200
    except Exception as e:
        app.logger.error(f"Error fetching subscription deliverables: {str(e)}")
        return jsonify({"error": str(e)}), 500

@app.route('/subscriptions/<int:subscription_id>/status', methods=['GET'])
def get_subscription_status(subscription_id):
    try:
        brand_id = session.get('brand_id')
        if not brand_id:
            return jsonify({"error": "Unauthorized"}), 403

        with get_db_connection() as conn:
            cursor = conn.cursor(cursor_factory=RealDictCursor)
            cursor.execute('''
                SELECT transaction_id
                FROM brand_subscriptions
                WHERE id = %s AND brand_id = %s
            ''', (subscription_id, brand_id))
            subscription = cursor.fetchone()
            if not subscription:
                return jsonify({"error": "Subscription not found"}), 404
            return jsonify({"transaction_id": subscription['transaction_id']}), 200
    except Exception as e:
        app.logger.error(f"Error fetching subscription status: {str(e)}")
        return jsonify({"error": str(e)}), 500

@app.route('/creators/<int:creator_id>/subscriptions', methods=['GET'])
def get_creator_subscriptions(creator_id):
    try:
        creator_id_session = session.get('creator_id')
        if not creator_id_session or creator_id_session != creator_id:
            return jsonify({"error": "Unauthorized"}), 403

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        cursor.execute('''
            SELECT bs.id, bs.package_id, bs.brand_id, b.name AS brand_name, 
                   csp.package_name, bs.duration_months, bs.start_date, bs.end_date, 
                   bs.status, bs.total_cost,
                   COALESCE((
                       SELECT COUNT(*) 
                       FROM messages m 
                       WHERE m.subscription_id = bs.id 
                       AND m.sender_type = 'brand' 
                       AND m.created_at > (
                           SELECT COALESCE(MAX(m2.created_at), '1970-01-01')
                           FROM messages m2 
                           WHERE m2.subscription_id = bs.id 
                           AND m2.sender_type = 'creator'
                       )
                   ), 0) AS unread_count
            FROM brand_subscriptions bs
            JOIN creator_subscription_packages csp ON bs.package_id = csp.id
            JOIN brands b ON bs.brand_id = b.id
            WHERE csp.creator_id = %s AND bs.status = 'active'
            ORDER BY bs.start_date DESC
        ''', (creator_id,))
        subscriptions = cursor.fetchall()
        conn.close()
        return jsonify(subscriptions), 200
    except Exception as e:
        app.logger.error(f"Error fetching creator subscriptions: {str(e)}")
        return jsonify({"error": str(e)}), 500


@app.route('/brands/me/stats', methods=['GET'])
def get_brand_stats():
    brand_id = session.get('brand_id')
    if not brand_id:
        return jsonify({"error": "Unauthorized"}), 403
    
    try:
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        # Active Campaigns: Count of campaigns with status 'active'
        cursor.execute('''
            SELECT COUNT(*) AS active_campaigns
            FROM campaigns
            WHERE brand_id = %s AND status = 'active'
        ''', (brand_id,))
        active_campaigns = cursor.fetchone()['active_campaigns']

        # Creator Applications: Total count of applications for the brand’s campaigns
        cursor.execute('''
            SELECT COUNT(*) AS creator_applications
            FROM campaign_applications
            WHERE brand_id = %s
        ''', (brand_id,))
        creator_applications = cursor.fetchone()['creator_applications']

        # Total Spend: Sum of campaign budgets and subscription total_cost
        cursor.execute('''
            SELECT 
                COALESCE(SUM(budget), 0) AS campaign_spend
            FROM campaigns
            WHERE brand_id = %s
        ''', (brand_id,))
        campaign_spend = cursor.fetchone()['campaign_spend']

        cursor.execute('''
            SELECT 
                COALESCE(SUM(total_cost), 0) AS subscription_spend
            FROM brand_subscriptions
            WHERE brand_id = %s
        ''', (brand_id,))
        subscription_spend = cursor.fetchone()['subscription_spend']

        total_spend = (campaign_spend or 0) + (subscription_spend or 0)

        conn.close()

        stats = {
            "active_campaigns": active_campaigns,
            "creator_applications": creator_applications,
            "total_spend": float(total_spend) if total_spend else 0.0
        }
        return jsonify(stats), 200
    except Exception as e:
        app.logger.error(f"Error fetching brand stats: {str(e)}")
        return jsonify({"error": str(e)}), 500
    finally:
        if 'conn' in locals():
            conn.close()

@app.route('/sponsor-draft', methods=['POST'])
def submit_sponsor_draft():
    try:
        # Log request details
        app.logger.info(f"📌 Attempting to create sponsor draft")
        app.logger.info(f"📌 Session Data: {sorted(session.keys())}")
        app.logger.info(f"📌 Form Data: {request.form.to_dict()}")
        app.logger.info(f"📌 Files Received: {request.files}")

        # Validate session
        creator_id = session.get('creator_id')
        if not creator_id:
            app.logger.error("Unauthorized: No creator_id in session")
            return jsonify({"error": "Unauthorized"}), 403

        # Extract form data
        description = request.form.get('description')
        platforms = request.form.get('platforms')
        min_bid = request.form.get('min_bid')
        audience_targets = request.form.get('audience_targets')
        content_format = request.form.get('content_format')
        topics = request.form.get('topics')
        gifting_invite_required = request.form.get('gifting_invite_required')
        projected_views = request.form.get('projected_views')
        bidding_deadline = request.form.get('bidding_deadline')
        snippet = request.files.get('snippet')

        # Validate required fields
        required_fields = {
            'description': description,
            'platforms': platforms,
            'audience_targets': audience_targets,
            'content_format': content_format,
            'topics': topics,
            'projected_views': projected_views,
            'bidding_deadline': bidding_deadline
        }
        missing_fields = [field for field, value in required_fields.items() if not value]
        if missing_fields:
            app.logger.error(f"Missing required fields: {missing_fields}")
            return jsonify({"error": f"Description, platforms, audience targets, content format, topics, projected views, and bidding deadline are required"}), 400

        # Validate min_bid as a number (if provided)
        if min_bid:
            try:
                min_bid = float(min_bid)
            except ValueError:
                app.logger.error(f"Invalid min_bid value: {min_bid}")
                return jsonify({"error": "Min bid must be a valid number"}), 400

        # Validate projected_views as a non-empty string
        if not isinstance(projected_views, str) or not projected_views.strip():
            app.logger.error(f"Invalid projected_views: {projected_views}")
            return jsonify({"error": "Projected views must be a non-empty string (e.g., '10K-50K' or '10000')"}), 400

        # Log bidding_deadline for debugging
        app.logger.info(f"Received bidding_deadline: {bidding_deadline}")

        # Handle snippet upload
        snippet_url = None
        if snippet:
            if not allowed_file(snippet.filename):
                app.logger.error(f"Invalid file type for snippet: {snippet.filename}")
                return jsonify({"error": "Invalid file type. Only video files are allowed (e.g., mp4, mov, webm, avi)"}), 400

            if snippet.content_length and snippet.content_length > 5 * 1024 * 1024:
                app.logger.error(f"Snippet file too large: {snippet.content_length} bytes")
                return jsonify({"error": "Snippet must be under 5MB"}), 400

            app.logger.info(f"Uploading snippet: {snippet.filename}")
            snippet_url = upload_file_to_supabase(snippet, "sponsor-snippets")
            if not snippet_url:
                app.logger.error("Failed to upload snippet to Supabase")
                return jsonify({"error": "Failed to upload snippet"}), 500
            app.logger.info(f"Snippet uploaded successfully: {snippet_url}")

        # Connect to database
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        cursor.execute(
            '''
            INSERT INTO sponsor_drafts (
                creator_id, description, platforms, min_bid, snippet_url, audience_target,
                content_format, topics, gifting_invite_required, projected_views, status, bidding_deadline
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'Approved', %s)
            RETURNING id
            ''',
            (
                creator_id, description, platforms, min_bid, snippet_url, audience_targets,
                content_format, topics, gifting_invite_required, projected_views, bidding_deadline
            )
        )
        draft = cursor.fetchone()
        if not draft:
            app.logger.error("Failed to insert sponsor draft")
            return jsonify({"error": "Failed to create sponsor draft"}), 500

        draft_id = draft['id']
        conn.commit()

        app.logger.info(f"Draft submitted successfully: ID {draft_id}")
        return jsonify({"message": "Draft submitted successfully", "draft_id": draft_id}), 201

    except Exception as e:
        app.logger.error(f"Error submitting sponsor draft: {str(e)}")
        if 'conn' in locals() and not conn.closed:
            conn.rollback()
        if 'cursor' in locals():
            cursor.close()
        if 'conn' in locals() and not conn.closed:
            conn.close()
        return jsonify({"error": str(e)}), 500

@app.route('/sponsor-drafts/<int:draft_id>/bid', methods=['POST'])
def submit_sponsor_bid(draft_id):
    try:
        brand_id = session.get('brand_id')
        if not brand_id:
            app.logger.error("Unauthorized: No brand_id in session")
            return jsonify({"error": "Unauthorized"}), 403

        data = request.get_json()
        app.logger.info(f"Received bid payload: {data}")
        creator_id = data.get('creator_id')
        bid_amount = data.get('bid_amount')
        pitch = data.get('pitch')

        # Validate required fields
        if not creator_id:
            app.logger.error(f"Missing creator_id in payload: {data}")
            return jsonify({"error": "Creator ID is required"}), 400
        if not bid_amount or not isinstance(bid_amount, (int, float)) or bid_amount <= 0:
            app.logger.error(f"Invalid or missing bid_amount: {bid_amount}")
            return jsonify({"error": "Bid amount is required and must be a positive number"}), 400
        try:
            creator_id = int(creator_id)
        except (ValueError, TypeError):
            app.logger.error(f"Invalid creator_id: {creator_id}")
            return jsonify({"error": "Creator ID must be a valid integer"}), 400

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        # Check if the draft exists, is approved, and matches creator_id
        cursor.execute(
            '''
            SELECT id, creator_id, min_bid 
            FROM sponsor_drafts 
            WHERE id = %s AND LOWER(status) = LOWER('approved') AND creator_id = %s
            ''',
            (draft_id, creator_id)
        )
        draft = cursor.fetchone()

        if not draft:
            conn.close()
            app.logger.error(f"Draft not found or not approved: draft_id={draft_id}, creator_id={creator_id}")
            return jsonify({"error": "Draft not found, not approved, or creator ID mismatch"}), 404

        if bid_amount < draft['min_bid']:
            conn.close()
            app.logger.error(f"Bid amount {bid_amount} is below minimum bid {draft['min_bid']} for draft_id={draft_id}")
            return jsonify({"error": f"Bid amount must be at least €{draft['min_bid']}"}), 400

        # Check for existing active bids
        cursor.execute(
            '''
            SELECT id 
            FROM sponsor_bids 
            WHERE draft_id = %s AND brand_id = %s AND status IN ('Pending', 'Accepted')
            ''',
            (draft_id, brand_id)
        )
        existing_bid = cursor.fetchone()
        if existing_bid:
            conn.close()
            app.logger.info(f"Duplicate bid detected: draft_id={draft_id}, brand_id={brand_id}, existing_bid_id={existing_bid['id']}")
            return jsonify({"error": "You already submitted a bid for this draft"}), 400

        # Insert the new bid 
        cursor.execute(
            '''
            INSERT INTO sponsor_bids (draft_id, brand_id, bid_amount, pitch, status, created_at)
            VALUES (%s, %s, %s, %s, 'Pending', NOW())
            RETURNING id
            ''',
            (draft_id, brand_id, bid_amount, pitch)
        )
        bid = cursor.fetchone()
        bid_id = bid['id']

        # Notify creator
        cursor.execute('SELECT user_id, username FROM creators WHERE id = %s', (creator_id,))
        creator = cursor.fetchone()
        if creator:
            cursor.execute('SELECT name FROM brands WHERE id = %s', (brand_id,))
            brand = cursor.fetchone()
            brand_name = brand['name'] if brand else f"Brand ID {brand_id}"
            create_notification(
                user_id=creator['user_id'],
                user_role='creator',
                event_type='Bid Submitted',
                data={
                    'draft_id': draft_id,
                    'bid_id': bid_id,
                    'brand_name': brand_name,
                    'bid_amount': bid_amount,
                    'pitch': pitch,
                    'creator_username': creator['username']
                },
                should_send_email=True
            )

        conn.commit()
        conn.close()
        app.logger.info(f"Bid placed successfully: bid_id={bid_id}")
        return jsonify({"message": "Bid submitted successfully", "bid_id": bid_id}), 200
    except Exception as e:
        app.logger.error(f"Error submitting sponsor bid: {str(e)}")
        if 'conn' in locals():
            conn.close()
        return jsonify({"error": str(e)}), 500

@app.route('/my-sponsor-drafts', methods=['GET'])
def get_my_sponsor_drafts():
    try:
        creator_id = session.get('creator_id')
        if not creator_id:
            return jsonify({"error": "Unauthorized"}), 403

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        cursor.execute('''
            SELECT 
                sd.id, 
                sd.description, 
                sd.platforms, 
                sd.min_bid, 
                sd.snippet_url,
                sd.audience_target AS audience_targets, 
                sd.content_format, 
                sd.topics,
                sd.gifting_invite_required, 
                sd.projected_views, 
                sd.status,
                sd.posting_date,
                sd.bidding_deadline,
                c.id AS creator_id,
                c.username,
                c.followers_count,
                c.engagement_rate,
                c.regions,
                c.image_profile,
                COALESCE((
                    SELECT json_agg(json_build_object(
                        'bid_id', sb.id,
                        'brand_id', sb.brand_id,
                        'brand_name', b.name,
                        'bid_amount', sb.bid_amount,
                        'pitch', sb.pitch,
                        'status', sb.status,
                        'booking_id', bk.id,
                        'booking_status', bk.status,
                        'content_status', bk.content_status,
                        'content_link', bk.content_link,
                        'submission_notes', bk.submission_notes,
                        'revision_notes', bk.revision_notes,
                        'payment_status', bk.payment_status
                    ))
                    FROM sponsor_bids sb
                    JOIN brands b ON sb.brand_id = b.id
                    LEFT JOIN bookings bk ON sb.draft_id = bk.draft_id AND sb.brand_id = bk.brand_id AND sb.status = 'Accepted'
                    WHERE sb.draft_id = sd.id
                ), '[]'::json) AS bids
            FROM sponsor_drafts sd
            JOIN creators c ON sd.creator_id = c.id
            WHERE sd.creator_id = %s
            ORDER BY sd.created_at DESC
        ''', (creator_id,))
        drafts = cursor.fetchall()

        # Parse JSONB fields into Python lists
        for draft in drafts:
            draft['platforms'] = json.loads(draft['platforms']) if draft['platforms'] and isinstance(draft['platforms'], str) else draft['platforms'] if isinstance(draft['platforms'], list) else []
            draft['audience_targets'] = json.loads(draft['audience_targets']) if draft['audience_targets'] and isinstance(draft['audience_targets'], str) else draft['audience_targets'] if isinstance(draft['audience_targets'], list) else []
            draft['topics'] = json.loads(draft['topics']) if draft['topics'] and isinstance(draft['topics'], str) else draft['topics'] if isinstance(draft['topics'], list) else []
            draft['bids'] = json.loads(draft['bids']) if draft['bids'] and isinstance(draft['bids'], str) else draft['bids'] if isinstance(draft['bids'], list) else []
            draft['regions'] = json.loads(draft['regions']) if draft['regions'] and isinstance(draft['regions'], str) else draft['regions'] if isinstance(draft['regions'], list) else []

        conn.close()
        return jsonify(drafts), 200
    except Exception as e:
        app.logger.error(f"Error fetching my sponsor drafts: {str(e)}")
        return jsonify({"error": str(e)}), 500

@app.route('/sponsor-bids/<int:bid_id>/action', methods=['POST'])
def handle_sponsor_bid_action(bid_id):
    try:
        creator_id = session.get('creator_id')
        if not creator_id:
            return jsonify({"error": "Unauthorized"}), 403

        data = request.get_json()
        action = data.get('action')

        if action not in ['accept', 'reject']:
            return jsonify({"error": "Invalid action"}), 400

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        cursor.execute('''
            SELECT sb.id, sb.draft_id, sb.brand_id, sb.bid_amount, sb.pitch, sb.status,
                   sd.creator_id, sd.gifting_invite_required, sd.description, sd.platforms, sd.posting_date
            FROM sponsor_bids sb
            JOIN sponsor_drafts sd ON sb.draft_id = sd.id
            WHERE sb.id = %s AND sd.creator_id = %s
        ''', (bid_id, creator_id))
        bid = cursor.fetchone()

        if not bid:
            conn.close()
            return jsonify({"error": "Bid not found or not authorized"}), 404

        if bid['status'] != 'Pending':
            conn.close()
            return jsonify({"error": "Bid is not in a pending state"}), 400

        cursor.execute('''
            UPDATE sponsor_bids 
            SET status = %s 
            WHERE id = %s
        ''', (action.capitalize(), bid_id))

        booking_id = None
        if action == 'accept':
            is_gifting = bid['gifting_invite_required'] == "Yes"
            brief = bid['description'] or "Sponsored post via Sponsor My Post"
            platforms = bid['platforms'] if isinstance(bid['platforms'], list) else json.loads(bid['platforms']) if isinstance(bid['platforms'], str) else []
            product_name = f"Sponsored Post on {platforms[0]}" if platforms else "Sponsored Post"
            promotion_date = bid['posting_date'] or datetime.datetime.now().strftime('%Y-%m-%d')

            app.logger.info(f"Creating booking for bid {bid_id} with type='Sponsor'")
            cursor.execute('''
                INSERT INTO bookings (
                    creator_id, brand_id, draft_id, promotion_date, is_gifting, product_name, product_link, 
                    brief, payment_method, status, content_status, payment_status, bid_amount, type, created_at, updated_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW(), NOW())
                RETURNING id, type
            ''', (
                bid['creator_id'], bid['brand_id'], bid['draft_id'], promotion_date, is_gifting, product_name,
                "https://example.com/product", brief, "stripe", "Confirmed", "Confirmed", "On Hold", bid['bid_amount'], "Sponsor"
            ))
            result = cursor.fetchone()
            booking_id = result['id']
            booking_type = result['type']
            app.logger.info(f"Booking created: id={booking_id}, type={booking_type}")

            if booking_type != "Sponsor":
                conn.rollback()
                app.logger.error(f"Booking {booking_id} type not set correctly: {booking_type}")
                return jsonify({"error": "Failed to set booking type"}), 500

            cursor.execute('''
                UPDATE sponsor_drafts 
                SET status = 'Sponsored' 
                WHERE id = %s
            ''', (bid['draft_id'],)
            )

            # Notify brand
            cursor.execute('SELECT user_id FROM brands WHERE id = %s', (bid['brand_id'],))
            brand = cursor.fetchone()
            if brand:
                cursor.execute('SELECT username FROM creators WHERE id = %s', (bid['creator_id'],))
                creator = cursor.fetchone()
                creator_username = creator['username'] if creator else f"Creator ID {bid['creator_id']}"
                try:
                    create_notification(
                        user_id=brand['user_id'],
                        user_role='brand',
                        event_type='BID_ACCEPTED',
                        data={
                            'draft_id': bid['draft_id'],
                            'bid_id': bid_id,
                            'booking_id': booking_id,
                            'bid_amount': float(bid['bid_amount']),  # Convert Decimal to float
                            'creator_username': creator_username
                        },
                        should_send_email=True
                    )
                except Exception as e:
                    app.logger.error(f"Failed to send brand notification for bid {bid_id}: {str(e)}")
                    # Continue execution despite notification failure

        conn.commit()
        conn.close()

        return jsonify({"message": f"Bid {action}ed successfully!", "booking_id": booking_id}), 200
    except Exception as e:
        app.logger.error(f"Error handling sponsor bid {bid_id}: {str(e)}")
        if 'conn' in locals():
            conn.rollback()
            conn.close()
        return jsonify({"error": str(e)}), 500

@app.route('/sponsor-drafts/<int:draft_id>', methods=['PUT'])
def update_sponsor_draft(draft_id):
    try:
        creator_id = session.get('creator_id')
        if not creator_id:
            app.logger.error("Unauthorized: No creator_id in session")
            return jsonify({"error": "Unauthorized"}), 403

        app.logger.info(f"Received form data for update: {dict(request.form)}")

        description = request.form.get('description')
        platforms = request.form.get('platforms')
        min_bid = request.form.get('min_bid')
        audience_targets = request.form.get('audience_targets')
        content_format = request.form.get('content_format')
        topics = request.form.get('topics')
        gifting_invite_required = request.form.get('gifting_invite_required')
        projected_views = request.form.get('projected_views')

        # Log the received values
        app.logger.info(f"Received values - description: {description}, platforms: {platforms}, audience_targets: {audience_targets}, topics: {topics}, min_bid: {min_bid}, gifting_invite_required: {gifting_invite_required}, projected_views: {projected_views}")

        if not description or not content_format or not projected_views:
            app.logger.error("Missing required fields")
            return jsonify({"error": "Description, content format, and projected views are required"}), 400

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        # Fetch the current draft data
        cursor.execute('''
            SELECT description, platforms, min_bid, audience_target, content_format, topics,
                   gifting_invite_required, projected_views, status
            FROM sponsor_drafts
            WHERE id = %s AND creator_id = %s
        ''', (draft_id, creator_id))
        draft = cursor.fetchone()
        if not draft:
            conn.close()
            return jsonify({"error": "Draft not found or unauthorized"}), 404

        # Log the current draft data before update
        app.logger.info(f"Draft before update: {draft}")

        # Check if there are accepted bids
        cursor.execute('SELECT COUNT(*) FROM sponsor_bids WHERE draft_id = %s AND status = %s', (draft_id, 'Accepted'))
        accepted_bids = cursor.fetchone()['count']
        if accepted_bids > 0:
            conn.close()
            return jsonify({"error": "Cannot edit draft with accepted bids"}), 400

        # Preserve existing data if new values are empty or invalid
        updated_platforms = platforms if platforms and platforms != '[]' and platforms != '' else draft['platforms']
        updated_audience_targets = audience_targets if audience_targets and audience_targets != '[]' and audience_targets != '' else draft['audience_target']
        updated_topics = topics if topics and topics != '[]' and topics != '' else draft['topics']
        updated_min_bid = min_bid if min_bid else draft['min_bid']
        updated_gifting_invite_required = gifting_invite_required if gifting_invite_required else draft['gifting_invite_required']

        # Log the values being used for the update
        app.logger.info(f"Values for update - description: {description}, platforms: {updated_platforms}, audience_targets: {updated_audience_targets}, topics: {updated_topics}, min_bid: {updated_min_bid}, gifting_invite_required: {updated_gifting_invite_required}, projected_views: {projected_views}")

        # Update the draft
        cursor.execute('''
            UPDATE sponsor_drafts
            SET description = %s, platforms = %s::jsonb, min_bid = %s, audience_target = %s::jsonb,
                content_format = %s, topics = %s::jsonb, gifting_invite_required = %s, projected_views = %s
            WHERE id = %s AND creator_id = %s
        ''', (
            description, updated_platforms, updated_min_bid, updated_audience_targets,
            content_format, updated_topics, updated_gifting_invite_required, projected_views,
            draft_id, creator_id
        ))
        conn.commit()

        # Fetch the updated draft to confirm the changes
        cursor.execute('SELECT * FROM sponsor_drafts WHERE id = %s AND creator_id = %s', (draft_id, creator_id))
        updated_draft = cursor.fetchone()
        app.logger.info(f"Draft after update: {updated_draft}")

        conn.close()

        app.logger.info(f"Draft updated successfully: ID {draft_id}")
        return jsonify({"message": "Draft updated successfully"}), 200
    except Exception as e:
        app.logger.error(f"Error updating sponsor draft: {str(e)}")
        return jsonify({"error": str(e)}), 500

@app.route('/bookings/<int:booking_id>/content', methods=['POST'])
def submit_booking_content(booking_id):
    try:
        user_id = session.get('user_id')
        user_role = session.get('user_role')
        if not user_id or not user_role:
            app.logger.error("No user_id or user_role in session")
            return jsonify({"error": "Unauthorized"}), 403

        data = request.json
        content_file_url = data.get('content_file_url')
        submission_notes = data.get('submission_notes')

        if not content_file_url:
            app.logger.error("No content_file_url provided")
            return jsonify({"error": "Content file URL is required"}), 400

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        # Fetch booking details
        cursor.execute(
            '''
            SELECT b.*, c.user_id AS creator_user_id, br.user_id AS brand_user_id
            FROM bookings b
            JOIN creators c ON b.creator_id = c.id
            JOIN brands br ON b.brand_id = br.id
            WHERE b.id = %s
            ''',
            (booking_id,)
        )
        booking = cursor.fetchone()
        if not booking:
            conn.close()
            app.logger.error(f"Booking {booking_id} not found")
            return jsonify({"error": "Booking not found"}), 404

        # Authorize user (only creator can submit content)
        if user_role != 'creator' or str(booking['creator_user_id']) != str(user_id):
            conn.close()
            app.logger.error(f"Unauthorized: creator_user_id={booking['creator_user_id']} does not match user_id={user_id}")
            return jsonify({"error": "Unauthorized"}), 403

        # Update booking with content
        cursor.execute(
            '''
            UPDATE bookings
            SET content_file_url = %s, submission_notes = %s, status = %s, content_status = %s, updated_at = %s
            WHERE id = %s
            RETURNING id, status, content_status, updated_at
            ''',
            (content_file_url, submission_notes, 'Draft Submitted', 'Draft Submitted', datetime.datetime.now(), booking_id)
        )
        updated_booking = cursor.fetchone()

        if not updated_booking:
            conn.rollback()
            conn.close()
            app.logger.error(f"Failed to update booking {booking_id}")
            return jsonify({"error": "Failed to update booking"}), 500

        # Notify creator
        create_notification(
            user_id=booking['creator_user_id'],
            user_role='creator',
            event_type='BOOKING_STEP_UPDATE',
            message=f"New content submitted for booking #{booking_id}",
            data={'booking_id': booking_id, 'status': 'Draft Submitted'},
            should_send_email=True
        )
        # Notify brand
        create_notification(
            user_id=booking['brand_user_id'],
            user_role='brand',
            event_type='BOOKING_STEP_UPDATE',
            message=f"New content submitted for booking #{booking_id}",
            data={'booking_id': booking_id, 'status': 'Draft Submitted'},
            should_send_email=True
        )

        conn.commit()
        conn.close()

        app.logger.info(f"Content submitted for booking {booking_id}")
        return jsonify({
            "message": "Content submitted successfully",
            "booking_id": updated_booking['id'],
            "status": updated_booking['status'],
            "content_status": updated_booking['content_status'],
            "updated_at": updated_booking['updated_at'].isoformat()
        }), 200
    except Exception as e:
        app.logger.error(f"Error submitting content for booking {booking_id}: {str(e)}")
        if 'conn' in locals():
            conn.rollback()
            conn.close()
        return jsonify({"error": str(e)}), 500

@app.route('/bookings/<int:booking_id>/confirm', methods=['PUT'])
def confirm_booking(booking_id):
    try:
        brand_id = session.get('brand_id')
        if not brand_id:
            return jsonify({"error": "Unauthorized: Must be logged in as a brand"}), 403

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        cursor.execute('''
            UPDATE bookings 
            SET status = 'Confirmed', content_status = 'Confirmed', updated_at = NOW()
            WHERE id = %s AND brand_id = %s AND status = 'Pending'
            RETURNING id, status, content_status
        ''', (booking_id, brand_id))
        booking = cursor.fetchone()
        conn.commit()
        conn.close()
        if not booking:
            return jsonify({"error": "Booking not found, not authorized, or not in Pending status"}), 404
        app.logger.info(f"Booking {booking_id} confirmed: status={booking['status']}, content_status={booking['content_status']}")
        return jsonify({"message": "Booking confirmed", "booking": booking}), 200
    except Exception as e:
        app.logger.error(f"Error confirming booking {booking_id}: {str(e)}")
        return jsonify({"error": str(e)}), 500

@app.route('/sponsor-drafts/<int:draft_id>', methods=['DELETE'])
def delete_sponsor_draft(draft_id):
    try:
        creator_id = session.get('creator_id')
        if not creator_id:
            return jsonify({"error": "Unauthorized"}), 403

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        
        # Check if draft exists and belongs to creator
        cursor.execute('SELECT status FROM sponsor_drafts WHERE id = %s AND creator_id = %s', (draft_id, creator_id))
        draft = cursor.fetchone()
        if not draft:
            return jsonify({"error": "Draft not found or unauthorized"}), 404

        # Check if there are accepted bids
        cursor.execute('SELECT COUNT(*) FROM sponsor_bids WHERE draft_id = %s AND status = %s', (draft_id, 'Accepted'))
        accepted_bids = cursor.fetchone()['count']
        if accepted_bids > 0:
            return jsonify({"error": "Cannot delete draft with accepted bids"}), 400

        # Delete the draft and any pending bids
        cursor.execute('DELETE FROM sponsor_bids WHERE draft_id = %s', (draft_id,))
        cursor.execute('DELETE FROM sponsor_drafts WHERE id = %s', (draft_id,))
        conn.commit()
        conn.close()

        return jsonify({"message": "Draft deleted successfully"}), 200
    except Exception as e:
        app.logger.error(f"Error deleting sponsor draft: {str(e)}")
        return jsonify({"error": str(e)}), 500

@app.route('/sponsor-drafts', methods=['GET'])
def get_sponsor_drafts():
    try:
        app.logger.info(f"🟢 Accessing /sponsor-drafts with session: {sorted(session.keys())}")
        if 'user_id' not in session or 'user_role' not in session or session['user_role'] != 'brand':
            app.logger.warning(f"Unauthorized access to /sponsor-drafts: session={sorted(session.keys())}")
            return jsonify({"error": "Unauthorized"}), 403

        brand_id = session.get('brand_id')
        if not brand_id:
            # Recover brand_id from database
            conn = get_db_connection()
            cursor = conn.cursor(cursor_factory=RealDictCursor)
            cursor.execute('SELECT id FROM brands WHERE user_id = %s', (session['user_id'],))
            brand = cursor.fetchone()
            conn.close()
            if not brand:
                app.logger.error(f"No brand found for user_id={session.get('user_id')}")
                return jsonify({"error": "Unauthorized: No brand ID"}), 403
            brand_id = brand['id']
            session['brand_id'] = brand_id
            session.modified = True
            app.logger.info(f"🟢 Recovered brand_id={brand_id} for user_id={session.get('user_id')}")

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        cursor.execute('''
            SELECT 
                sd.id, 
                sd.description, 
                sd.platforms, 
                sd.min_bid, 
                sd.snippet_url,
                sd.audience_target AS audience_targets, 
                sd.content_format, 
                sd.topics,
                sd.gifting_invite_required, 
                sd.projected_views, 
                sd.status,
                sd.posting_date,
                sd.bidding_deadline,
                c.id AS creator_id,
                c.username,
                c.followers_count,
                c.engagement_rate,
                c.regions,
                c.image_profile,
                (SELECT COUNT(*) FROM sponsor_bids sb WHERE sb.draft_id = sd.id) AS bid_count
            FROM sponsor_drafts sd
            JOIN creators c ON sd.creator_id = c.id
            WHERE sd.status = 'Approved'
            ORDER BY sd.created_at DESC
        ''')
        drafts = cursor.fetchall()

        # Parse JSONB fields into Python lists
        for draft in drafts:
            draft['platforms'] = json.loads(draft['platforms']) if draft['platforms'] and isinstance(draft['platforms'], str) else draft['platforms'] if isinstance(draft['platforms'], list) else []
            draft['audience_targets'] = json.loads(draft['audience_targets']) if draft['audience_targets'] and isinstance(draft['audience_targets'], str) else draft['audience_targets'] if isinstance(draft['audience_targets'], list) else []
            draft['topics'] = json.loads(draft['topics']) if draft['topics'] and isinstance(draft['topics'], str) else draft['topics'] if isinstance(draft['topics'], list) else []
            draft['regions'] = json.loads(draft['regions']) if draft['regions'] and isinstance(draft['regions'], str) else draft['regions'] if isinstance(draft['regions'], list) else []

        conn.close()
        return jsonify(drafts), 200
    except Exception as e:
        app.logger.error(f"🔥 Error fetching sponsor drafts: {str(e)}")
        return jsonify({"error": str(e)}), 500

@app.route('/my-sponsor-bids', methods=['GET'])
def get_my_sponsor_bids():
    try:
        app.logger.info(f"🟢 Accessing /my-sponsor-bids with session: {sorted(session.keys())}")
        if 'user_id' not in session or 'user_role' not in session or session['user_role'] != 'brand':
            app.logger.warning(f"Unauthorized access to /my-sponsor-bids: session={sorted(session.keys())}")
            return jsonify({"error": "Unauthorized"}), 403

        brand_id = session.get('brand_id')
        if not brand_id:
            # Recover brand_id from database
            conn = get_db_connection()
            cursor = conn.cursor(cursor_factory=RealDictCursor)
            cursor.execute('SELECT id FROM brands WHERE user_id = %s', (session['user_id'],))
            brand = cursor.fetchone()
            conn.close()
            if not brand:
                app.logger.error(f"No brand found for user_id={session.get('user_id')}")
                return jsonify({"error": "Unauthorized: No brand ID"}), 403
            brand_id = brand['id']
            session['brand_id'] = brand_id
            session.modified = True
            app.logger.info(f"🟢 Recovered brand_id={brand_id} for user_id={session.get('user_id')}")

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        cursor.execute('''
            SELECT 
                sb.id AS bid_id,
                sb.draft_id,
                sb.bid_amount,
                sb.pitch,
                sb.status,
                sd.description AS draft_description,
                c.id AS creator_id,
                c.username AS creator_username,
                c.followers_count,
                c.engagement_rate,
                c.image_profile,
                sd.platforms,
                sd.projected_views,
                sd.bidding_deadline,
                bk.id AS booking_id,
                bk.status AS booking_status,
                bk.content_status,
                bk.content_link,
                bk.submission_notes,
                bk.revision_notes,
                bk.payment_status
            FROM sponsor_bids sb
            JOIN sponsor_drafts sd ON sb.draft_id = sd.id
            JOIN creators c ON sd.creator_id = c.id
            LEFT JOIN bookings bk ON sb.draft_id = bk.draft_id AND sb.brand_id = bk.brand_id AND sb.status = 'Accepted'
            WHERE sb.brand_id = %s
            ORDER BY sb.created_at DESC
        ''', (brand_id,))
        bids = cursor.fetchall()

        # Parse JSONB fields
        for bid in bids:
            bid['platforms'] = json.loads(bid['platforms']) if bid['platforms'] and isinstance(bid['platforms'], str) else bid['platforms'] if isinstance(bid['platforms'], list) else []

        conn.close()
        return jsonify(bids), 200
    except Exception as e:
        app.logger.error(f"🔥 Error fetching sponsor bids: {str(e)}")
        return jsonify({"error": str(e)}), 500



@app.route('/bookings/<int:booking_id>/review-content', methods=['POST'])
def review_booking_content(booking_id):
    try:
        brand_id = session.get('brand_id')
        if not brand_id:
            app.logger.error("Unauthorized: No brand_id in session")
            return jsonify({"error": "Unauthorized"}), 403

        data = request.get_json()
        action = data.get('action')  # "approve" or "request-revision"
        revision_notes = data.get('revision_notes')

        if action not in ['approve', 'request-revision']:
            app.logger.error(f"Invalid action for booking {booking_id}: {action}")
            return jsonify({"error": "Invalid action"}), 400

        if action == 'request-revision' and not revision_notes:
            app.logger.error(f"Revision notes required for request-revision on booking {booking_id}")
            return jsonify({"error": "Revision notes are required when requesting revisions"}), 400

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        # Fetch booking details with user IDs
        cursor.execute('''
            SELECT b.id, b.brand_id, b.creator_id, b.content_status, b.product_name,
                   c.user_id AS creator_user_id, br.user_id AS brand_user_id,
                   c.username AS creator_username
            FROM bookings b
            JOIN creators c ON b.creator_id = c.id
            JOIN brands br ON b.brand_id = br.id
            WHERE b.id = %s AND b.brand_id = %s
        ''', (booking_id, brand_id))
        booking = cursor.fetchone()

        if not booking:
            conn.close()
            app.logger.error(f"Booking {booking_id} not found or not authorized for brand {brand_id}")
            return jsonify({"error": "Booking not found or not authorized"}), 404

        # Allow both "Submitted" and "Draft Submitted" as reviewable statuses
        if booking['content_status'] not in ['Submitted', 'Draft Submitted']:
            conn.close()
            app.logger.error(f"Cannot review content for booking {booking_id} in status {booking['content_status']}")
            return jsonify({"error": "Content cannot be reviewed in the current status"}), 400

        # Update booking status
        new_status = 'Approved' if action == 'approve' else 'Revision Requested'
        if action == 'approve':
            cursor.execute('''
                UPDATE bookings
                SET status = %s,
                    content_status = %s,
                    revision_notes = NULL,
                    updated_at = NOW()
                WHERE id = %s
            ''', (new_status, new_status, booking_id))
        else:  # request-revision
            cursor.execute('''
                UPDATE bookings
                SET status = %s,
                    content_status = %s,
                    revision_notes = %s,
                    updated_at = NOW()
                WHERE id = %s
            ''', (new_status, new_status, revision_notes, booking_id))

        # Send notifications
        if action == 'approve':
            # Notify creator
            create_notification(
                user_id=booking['creator_user_id'],
                user_role='creator',
                event_type='CONTENT_APPROVED',
                message=f"Your content for booking #{booking_id} was approved by the brand.",
                data={'booking_id': booking_id, 'product_name': booking['product_name']},
                should_send_email=True
            )
            # Notify brand
            create_notification(
                user_id=booking['brand_user_id'],
                user_role='brand',
                event_type='CONTENT_APPROVED_CONFIRMATION',
                message=f"You approved content for booking #{booking_id} by @{booking['creator_username']}.",
                data={'booking_id': booking_id, 'product_name': booking['product_name']},
                should_send_email=True
            )
        elif action == 'request-revision':
            # Notify creator
            create_notification(
                user_id=booking['creator_user_id'],
                user_role='creator',
                event_type='CONTENT_REVISION_REQUESTED',
                message=f"Revision requested for booking #{booking_id}. Feedback: {revision_notes}",
                data={'booking_id': booking_id, 'product_name': booking['product_name'], 'revision_notes': revision_notes},
                should_send_email=True
            )

        conn.commit()
        app.logger.info(f"✅ Booking {booking_id} content {action}d: new_status={new_status}")
        conn.close()
        return jsonify({"message": f"Content {action}d successfully"}), 200
    except Exception as e:
        app.logger.error(f"🔥 Error reviewing content for booking {booking_id}: {str(e)}")
        if 'conn' in locals():
            conn.rollback()
            conn.close()
        return jsonify({"error": str(e)}), 500

@app.route('/bookings/<int:booking_id>/confirm-published', methods=['POST'])
def confirm_published(booking_id):
    try:
        brand_id = session.get('brand_id')
        if not brand_id:
            return jsonify({"error": "Unauthorized"}), 403

        data = request.get_json()
        payment_method = data.get('payment_method')
        app.logger.info(f"Confirming payment for booking {booking_id} with method {payment_method}")

        if not payment_method:
            return jsonify({"error": "Payment method is required"}), 400

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        cursor.execute('SELECT content_status, payment_status, bid_amount FROM bookings WHERE id = %s AND brand_id = %s', (booking_id, brand_id))
        booking = cursor.fetchone()

        if not booking:
            conn.close()
            return jsonify({"error": "Booking not found"}), 404

        app.logger.info(f"Booking {booking_id} state: content_status={booking['content_status']}, payment_status={booking['payment_status']}, bid_amount={booking['bid_amount']}")

        if booking['content_status'] != 'Published' or booking['payment_status'] not in ['On Hold', 'Pending']:
            conn.close()
            return jsonify({"error": "Booking not in correct state for payment (must be Published and On Hold or Pending)"}), 400

        if booking['bid_amount'] is None or booking['bid_amount'] <= 0:
            conn.close()
            return jsonify({"error": "Invalid or missing bid amount for payment"}), 400

        if payment_method == 'stripe':
            intent = stripe.PaymentIntent.create(
                amount=int(booking['bid_amount'] * 100),
                currency='eur',
                metadata={'booking_id': booking_id},
            )
            # Update to Pending only after successful intent creation
            cursor.execute('''
                UPDATE bookings 
                SET payment_status = 'Pending', updated_at = NOW()
                WHERE id = %s
            ''', (booking_id,))
            conn.commit()
            conn.close()
            return jsonify({"client_secret": intent.client_secret}), 200
        elif payment_method == 'paypal':
            payment = paypalrestsdk.Payment({
                "intent": "sale",
                "payer": {"payment_method": "paypal"},
                "transactions": [{
                    "amount": {"total": str(booking['bid_amount']), "currency": "EUR"},
                    "description": f"Payment for booking {booking_id}"
                }],
                "redirect_urls": {
                    "return_url": "http://localhost:3000/payment-success",
                    "cancel_url": "http://localhost:3000/payment-failed"
                }
            })

            if payment.create():
                approval_url = next(link.href for link in payment.links if link.rel == "approval_url")
                # Update to Pending only after successful payment creation
                cursor.execute('''
                    UPDATE bookings 
                    SET payment_status = 'Pending', updated_at = NOW()
                    WHERE id = %s
                ''', (booking_id,))
                conn.commit()
                conn.close()
                return jsonify({"approval_url": approval_url}), 200
            else:
                conn.close()
                return jsonify({"error": payment.error.get('message', 'PayPal payment creation failed')}), 400
        else:
            conn.close()
            return jsonify({"error": "Invalid payment method"}), 400
    except Exception as e:
        app.logger.error(f"Error confirming published content: {str(e)}")
        if 'conn' in locals():
            conn.close()
        return jsonify({"error": str(e)}), 500

@app.route('/bookings/<int:booking_id>/complete-payment', methods=['POST'])
def complete_payment(booking_id):
    try:
        brand_id = session.get('brand_id')
        if not brand_id:
            return jsonify({"error": "Unauthorized"}), 403

        data = request.get_json()
        payment_intent_id = data.get('payment_intent_id')  # For Stripe

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        cursor.execute('SELECT payment_status FROM bookings WHERE id = %s AND brand_id = %s', (booking_id, brand_id))
        booking = cursor.fetchone()

        if not booking or booking['payment_status'] != 'Pending':
            conn.close()
            return jsonify({"error": "Payment not pending or booking not found"}), 400

        cursor.execute('''
            UPDATE bookings 
            SET content_status = 'Completed', status = 'Completed', payment_status = 'Paid', 
                updated_at = NOW()
            WHERE id = %s
        ''', (booking_id,))
        conn.commit()
        conn.close()
        return jsonify({"message": "Payment completed successfully"}), 200
    except Exception as e:
        app.logger.error(f"Error completing payment: {str(e)}")
        return jsonify({"error": str(e)}), 500

@app.route('/bookings/<int:booking_id>/complete-payment', methods=['POST', 'OPTIONS'])
def complete_booking_payment(booking_id):
    if request.method == 'OPTIONS':
        response = jsonify({"message": "CORS preflight successful"})
        response.headers['Access-Control-Allow-Origin'] = 'http://localhost:3000'
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        response.headers['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
        return response, 200

    try:
        brand_id = session.get('brand_id')
        app.logger.debug(f"Session data for booking {booking_id}: {sorted(session.keys())}")
        if not brand_id:
            app.logger.error(f"No brand_id in session for booking {booking_id}")
            return jsonify({"error": "Unauthorized: No brand ID in session"}), 403

        data = request.get_json()
        app.logger.debug(f"Received payload for booking {booking_id}: {data}")
        payment_intent_id = data.get('payment_intent_id')  # For Stripe
        payment_id = data.get('payment_id')  # For PayPal
        payer_id = data.get('payer_id')  # For PayPal
        token = data.get('token')  # For PayPal (optional)

        with get_db_connection() as conn:
            conn.autocommit = False
            cursor = conn.cursor(cursor_factory=RealDictCursor)

            # Fetch booking details
            cursor.execute(
                '''
                SELECT id, brand_id, creator_id, content_status, payment_status, bid_amount, price, transaction_id,
                       payment_method, platform_fee, c.user_id AS creator_user_id, br.user_id AS brand_user_id, c.username AS creator_username
                FROM bookings b
                JOIN creators c ON b.creator_id = c.id
                JOIN brands br ON b.brand_id = br.id
                WHERE id = %s AND brand_id = %s
                ''',
                (booking_id, brand_id)
            )
            booking = cursor.fetchone()

            if not booking:
                conn.rollback()
                app.logger.error(f"Booking {booking_id} not found for brand {brand_id}")
                # Debug: Check if booking exists at all
                cursor.execute('SELECT id, brand_id, payment_method FROM bookings WHERE id = %s', (booking_id,))
                any_booking = cursor.fetchone()
                app.logger.debug(f"Booking existence check: {any_booking}")
                return jsonify({"error": "Booking not found or not authorized"}), 404

            app.logger.debug(f"Booking {booking_id} details: {dict(booking)}")

            if booking['payment_status'] == 'Completed':
                conn.rollback()
                app.logger.info(f"Payment already completed for booking {booking_id}")
                return jsonify({"message": "Payment already completed", "booking": dict(booking)}), 200

            if booking['payment_status'] != 'Pending':
                conn.rollback()
                app.logger.error(f"Payment not pending for booking {booking_id}, current status: {booking['payment_status']}")
                return jsonify({"error": f"Payment not pending, current status: {booking['payment_status']}"}), 400

            if booking['content_status'] != 'Published':
                conn.rollback()
                app.logger.error(f"Booking {booking_id} not Published, current content_status: {booking['content_status']}")
                return jsonify({"error": "Booking must be Published"}), 400

            amount = booking['bid_amount'] or booking['price']
            if not amount:
                conn.rollback()
                app.logger.error(f"Booking {booking_id} has no valid amount")
                return jsonify({"error": "Booking amount not set"}), 400

            transaction_id = None
            if booking['payment_method'] == 'stripe' and payment_intent_id:
                intent = stripe.PaymentIntent.retrieve(payment_intent_id)
                if intent.status != 'succeeded':
                    conn.rollback()
                    app.logger.error(f"Stripe payment {payment_intent_id} not succeeded for booking {booking_id}")
                    return jsonify({"error": "Stripe payment not successful"}), 400
                if intent.amount != int(amount * 100):
                    conn.rollback()
                    app.logger.error(f"Stripe payment amount mismatch for booking {booking_id}: expected {int(amount * 100)}, got {intent.amount}")
                    return jsonify({"error": "Payment amount mismatch"}), 400
                transaction_id = payment_intent_id

                commission_amount = booking['platform_fee'] * 100 if booking['platform_fee'] else 0
                transfer_amount = intent.amount - commission_amount
                app.logger.info(f"Stripe PaymentIntent {payment_intent_id} for booking {booking_id}: total={intent.amount}, commission={commission_amount}, transfer={transfer_amount}")

            elif booking['payment_method'] == 'paypal' and payment_id and payer_id:
                try:
                    payment = Payment.find(payment_id)
                    app.logger.debug(f"PayPal payment {payment_id} state before execution: {payment.state}")
                    if payment.execute({"payer_id": payer_id}):
                        if payment.state != 'approved':
                            conn.rollback()
                            app.logger.error(f"PayPal payment {payment_id} not approved for booking {booking_id}: state={payment.state}")
                            return jsonify({"error": "PayPal payment not approved"}), 400
                        payment_amount = float(payment.transactions[0].amount.total)
                        if int(payment_amount * 100) != int(amount * 100):
                            conn.rollback()
                            app.logger.error(f"PayPal payment amount mismatch for booking {booking_id}: expected {int(amount * 100)}, got {int(payment_amount * 100)}")
                            return jsonify({"error": "PayPal payment amount mismatch"}), 400
                        transaction_id = payment_id

                        commission_amount = booking['platform_fee'] * 100 if booking['platform_fee'] else 0
                        transfer_amount = int(payment_amount * 100) - commission_amount
                        app.logger.info(f"PayPal payment {payment_id} for booking {booking_id}: total={payment_amount*100}, commission={commission_amount}, transfer={transfer_amount}")
                    else:
                        conn.rollback()
                        app.logger.error(f"PayPal payment execution failed for booking {booking_id}: {payment.error}")
                        return jsonify({"error": f"PayPal payment execution failed: {payment.error}"}), 400
                except paypalrestsdk.exceptions.ResourceNotFound:
                    conn.rollback()
                    app.logger.error(f"PayPal payment {payment_id} not found for booking {booking_id}")
                    return jsonify({"error": "PayPal payment not found"}), 404
                except Exception as e:
                    conn.rollback()
                    app.logger.error(f"PayPal API error for payment {payment_id} in booking {booking_id}: {str(e)}")
                    return jsonify({"error": f"PayPal API error: {str(e)}"}), 400
            else:
                conn.rollback()
                app.logger.error(f"Invalid payment details for booking {booking_id}: payment_method={booking['payment_method']}, payment_intent_id={payment_intent_id}, payment_id={payment_id}, payer_id={payer_id}")
                return jsonify({"error": "Invalid payment details provided: incorrect payment method or missing IDs"}), 400

            # Update booking status
            cursor.execute(
                '''
                UPDATE bookings
                SET payment_status = 'Completed',
                    status = 'Completed',
                    content_status = 'Completed',
                    transaction_id = %s,
                    updated_at = NOW()
                WHERE id = %s
                RETURNING id, payment_status, status, content_status, transaction_id, platform_fee
                ''',
                (transaction_id, booking_id)
            )
            updated_booking = cursor.fetchone()

            # Send notifications
            notification_data = {
                'booking_id': booking_id,
                'amount': float(amount),
                'platform_fee': float(booking['platform_fee'] or 0),
                'creator_username': booking['creator_username']
            }

            try:
                create_notification(
                    user_id=booking['creator_user_id'],
                    user_role='creator',
                    event_type='PAYMENT_COMPLETED',
                    data=notification_data,
                    should_send_email=True
                )
            except Exception as e:
                app.logger.error(f"Failed to send creator notification for booking {booking_id}: {str(e)}")

            try:
                create_notification(
                    user_id=booking['brand_user_id'],
                    user_role='brand',
                    event_type='PAYMENT_COMPLETED',
                    data=notification_data,
                    should_send_email=True
                )
            except Exception as e:
                app.logger.error(f"Failed to send brand notification for booking {booking_id}: {str(e)}")

            conn.commit()
            app.logger.info(f"Payment completed for booking {booking_id}: platform_fee={updated_booking['platform_fee']}, transaction_id={transaction_id}")
            return jsonify({
                "message": "Payment completed successfully",
                "booking_id": updated_booking['id'],
                "payment_status": updated_booking['payment_status'],
                "status": updated_booking['status'],
                "content_status": updated_booking['content_status'],
                "transaction_id": updated_booking['transaction_id'],
                "platform_fee": updated_booking['platform_fee']
            }), 200

    except stripe.error.StripeError as e:
        app.logger.error(f"Stripe error completing payment for booking {booking_id}: {str(e)}")
        if 'conn' in locals():
            conn.rollback()
        return jsonify({"error": f"Stripe error: {str(e)}"}), 400
    except Exception as e:
        app.logger.error(f"Error completing payment for booking {booking_id}: {str(e)}")
        if 'conn' in locals():
            conn.rollback()
        return jsonify({"error": str(e)}), 500

# Endpoint to check payment status and update booking (optional for polling)
@app.route('/bookings/<int:booking_id>/payment-status', methods=['GET'])
def check_payment_status(booking_id):
    try:
        brand_id = session.get('brand_id')
        if not brand_id:
            return jsonify({"error": "Unauthorized"}), 403

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        cursor.execute('''
            SELECT id, payment_status, transaction_id
            FROM bookings
            WHERE id = %s AND brand_id = %s
        ''', (booking_id, brand_id))
        booking = cursor.fetchone()

        if not booking:
            conn.close()
            return jsonify({"error": "Booking not found or not authorized"}), 404

        if booking['payment_status'] == 'Completed':
            conn.close()
            return jsonify({"status": "Completed", "transaction_id": booking['transaction_id']}), 200

        if booking['transaction_id']:
            intent = stripe.PaymentIntent.retrieve(booking['transaction_id'])
            if intent.status == 'succeeded':
                cursor.execute('''
                    UPDATE bookings
                    SET payment_status = 'Completed',
                        status = 'Completed',
                        content_status = 'Completed',
                        updated_at = NOW()
                    WHERE id = %s
                ''', (booking_id,))
                conn.commit()
                conn.close()
                return jsonify({"status": "Completed", "transaction_id": booking['transaction_id']}), 200

        conn.close()
        return jsonify({"status": "Pending"}), 200

    except stripe.error.StripeError as e:
        app.logger.error(f"Stripe error checking payment status: {str(e)}")
        conn.close()
        return jsonify({"error": f"Payment status error: {str(e)}"}), 400
    except Exception as e:
        app.logger.error(f"Error checking payment status: {str(e)}")
        conn.close()
        return jsonify({"error": str(e)}), 500


@app.route('/packages', methods=['GET'])
def get_packages():
    try:
        creator_id = session.get("creator_id")
        if not creator_id:
            print("🚨 ERROR: Creator ID is missing from session!")
            return jsonify({"error": "Unauthorized - Creator ID not found in session"}), 403
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        cursor.execute("SELECT * FROM creator_subscription_packages WHERE creator_id = %s", (creator_id,))
        packages = cursor.fetchall()
        cursor.close()
        conn.close()
        print(f"🟢 Returning packages for creator_id {creator_id}:", packages)  # Log returned data
        return jsonify(packages), 200
    except Exception as e:
        print(f"🔥 Error fetching packages: {e}")
        return jsonify({"error": str(e)}), 500



# Route to update package status
@app.route('/packages/<int:id>/status', methods=['PUT', 'OPTIONS'])
def update_package_status(id):
    if request.method == 'OPTIONS':
        print(f"📌 Handling OPTIONS request for /packages/{id}/status")
        response = jsonify({"message": "CORS preflight successful"})
        response.headers['Access-Control-Allow-Origin'] = 'http://localhost:3000'
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        response.headers['Access-Control-Allow-Methods'] = 'PUT, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
        return response, 200

    try:
        data = request.json
        new_status = data.get('status')
        
        if new_status not in ['active', 'paused', 'inactive']:
            app.logger.error(f"Invalid status: {new_status}")
            return jsonify({"error": "Invalid status"}), 400

        conn = get_db_connection()
        cursor = conn.cursor()

        cursor.execute('''
            UPDATE creator_subscription_packages 
            SET status = %s, updated_at = NOW()
            WHERE id = %s
            RETURNING id
        ''', (new_status, id))

        updated_id = cursor.fetchone()
        if not updated_id:
            conn.close()
            return jsonify({"error": "Package not found"}), 404

        conn.commit()
        cursor.close()
        conn.close()

        print(f"🟢 Package {id} status updated to {new_status}")
        return jsonify({"message": "Package status updated successfully!"}), 200
    except Exception as e:
        app.logger.error(f"Error updating package status {id}: {str(e)}")
        return jsonify({"error": str(e)}), 500


# Route to update a package (offer)
@app.route('/packages/<int:id>', methods=['PUT', 'OPTIONS'])
def update_package(id):
    if request.method == 'OPTIONS':
        print(f"📌 Handling OPTIONS request for /packages/{id}")
        response = jsonify({"message": "CORS preflight successful"})
        response.headers['Access-Control-Allow-Origin'] = 'http://localhost:3000'
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        response.headers['Access-Control-Allow-Methods'] = 'PUT, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
        return response, 200

    try:
        data = request.get_json()
        print(f"🟢 Received PUT Data for Package {id}:", data)

        package_name = data.get("package_name")
        deliverables = data.get("deliverables")
        frequency = data.get("frequency")
        description = data.get("description")
        price = data.get("price")

        if not all([package_name, deliverables, frequency, description, price]):
            app.logger.error("Missing required fields")
            return jsonify({"error": "All fields (package_name, deliverables, frequency, description, price) are required"}), 400

        # Updated validation: Accept 'platform' instead of 'platforms', allow optional fields
        if not isinstance(deliverables, list) or not all(
            isinstance(d, dict) and 'type' in d and 'quantity' in d and ('platform' in d or 'platforms' in d) 
            for d in deliverables
        ):
            app.logger.error("Invalid deliverables format")
            return jsonify({"error": "Deliverables must be an array of objects with type, quantity, and platform"}), 400

        valid_frequencies = ['monthly', 'quarterly']
        if frequency not in valid_frequencies:
            app.logger.error(f"Invalid frequency: {frequency}")
            return jsonify({"error": f"Invalid frequency. Must be one of: {', '.join(valid_frequencies)}"}), 400

        # Normalize deliverables to use 'platforms' if needed (optional compatibility)
        normalized_deliverables = [
            {**d, 'platforms': d.get('platform') if 'platform' in d else d.get('platforms', [])} 
            for d in deliverables
        ]

        conn = get_db_connection()
        cursor = conn.cursor()

        cursor.execute('''
            UPDATE creator_subscription_packages 
            SET package_name = %s, deliverables = %s::jsonb, frequency = %s, description = %s, price = %s, updated_at = NOW()
            WHERE id = %s
            RETURNING id
        ''', (package_name, json.dumps(normalized_deliverables), frequency, description, price, id))

        updated_id = cursor.fetchone()
        if not updated_id:
            conn.close()
            return jsonify({"error": "Package not found"}), 404

        conn.commit()
        cursor.close()
        conn.close()

        print(f"🟢 Package {id} updated successfully")
        return jsonify({"message": "Package updated successfully!"}), 200
    except Exception as e:
        app.logger.error(f"Error updating package {id}: {str(e)}")
        return jsonify({"error": str(e)}), 500

# Route to delete a package
@app.route('/packages/<int:id>', methods=['DELETE'])
def delete_package(id):
    try:
        creator_id = session.get('creator_id', 1)  # Hardcode for testing, replace with session logic
        
        if not creator_id:
            return jsonify({'error': 'Unauthorized'}), 403
        
        conn = get_db_connection()
        cursor = conn.cursor()

        cursor.execute('DELETE FROM packages WHERE id = %s AND creator_id = %s', (id, creator_id))

        if cursor.rowcount == 0:  # Check if a row was deleted
            return jsonify({'error': 'Package not found or unauthorized action'}), 404

        conn.commit()
        cursor.close()
        conn.close()

        return jsonify({'message': 'Package deleted successfully!'}), 200

    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/creator-offers', methods=['GET'])
def get_creator_offers():
    try:
        keyword = request.args.get('keyword', '').strip().lower()
        keyword = f"%{keyword}%" if keyword else '%'
        content_formats = request.args.getlist('content_formats[]') or None
        platforms = request.args.getlist('platforms[]') or None
        topics = request.args.getlist('topics[]') or None
        audience_targets = request.args.getlist('audience_target[]') or None
        gifting_invite_required = request.args.get('gifting_invite_required', type=str, default=None)
        min_followers = request.args.get('min_followers', type=int, default=None)
        max_followers = request.args.get('max_followers', type=int, default=None)
        min_bid = request.args.get('min_bid', type=float, default=None)
        max_bid = request.args.get('max_bid', type=float, default=None)
        projected_views = request.args.getlist('projected_views[]') or None

        conn = get_db_connection()
        if not conn:
            return jsonify({'error': 'Database connection failed'}), 500
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        # Debug: Verify schema and search path
        cursor.execute("SHOW search_path")
        search_path = cursor.fetchone()['search_path']
        app.logger.debug(f"Current search_path: {search_path}")
        cursor.execute("SELECT column_name FROM information_schema.columns WHERE table_name = 'sponsor_drafts'")
        columns = [row['column_name'] for row in cursor.fetchall()]
        app.logger.debug(f"sponsor_drafts columns: {columns}")
        if platforms:
            app.logger.debug(f"Platforms filter: {platforms}")

        query = '''
            SELECT 
                c.id AS creator_id,
                c.username AS name,
                c.bio,
                c.followers_count,
                c.niche,
                c.regions,
                c.platforms AS creator_platforms,
                c.primary_age_range,
                c.image_profile,
                c.social_links,
                p.id AS offer_id,
                p.package_name,
                p.price,
                p.content_type AS content_format,
                NULL AS deliverables,
                p.description,
                NULL AS frequency,
                p.status,
                'Package' AS type,
                NULL::numeric AS min_bid,
                NULL::date AS bidding_deadline,
                NULL AS projected_views,
                NULL AS platforms,
                NULL AS topics,
                NULL AS audience_target,
                NULL AS gifting_invite_required,
                NULL AS snippet_url
            FROM 
                creators c
            JOIN 
                packages p ON c.id = p.creator_id
            WHERE 
                p.status = 'active'
            UNION
            SELECT 
                c.id AS creator_id,
                c.username AS name,
                c.bio,
                c.followers_count,
                c.niche,
                c.regions,
                c.platforms AS creator_platforms,
                c.primary_age_range,
                c.image_profile,
                c.social_links,
                sp.id AS offer_id,
                sp.package_name,
                sp.price,
                NULL AS content_format,
                sp.deliverables,
                sp.description,
                sp.frequency,
                sp.status,
                'Subscription' AS type,
                NULL::numeric AS min_bid,
                NULL::date AS bidding_deadline,
                NULL AS projected_views,
                NULL AS platforms,
                NULL AS topics,
                NULL AS audience_target,
                NULL AS gifting_invite_required,
                NULL AS snippet_url
            FROM 
                creators c
            JOIN 
                creator_subscription_packages sp ON c.id = sp.creator_id
            WHERE 
                sp.status = 'active'
            UNION
            SELECT 
                c.id AS creator_id,
                c.username AS name,
                c.bio,
                c.followers_count,
                c.niche,
                c.regions,
                c.platforms AS creator_platforms,
                c.primary_age_range,
                c.image_profile,
                c.social_links,
                sd.id AS offer_id,
                sd.description AS package_name,
                sd.min_bid AS price,
                sd.content_format,
                NULL AS deliverables,
                sd.description,
                NULL AS frequency,
                sd.status,
                'Sponsor' AS type,
                sd.min_bid,
                sd.bidding_deadline,
                sd.projected_views,
                sd.platforms,
                sd.topics,
                sd.audience_target,
                sd.gifting_invite_required,
                sd.snippet_url AS snippet_url
            FROM 
                creators c
            JOIN 
                public.sponsor_drafts sd ON c.id = sd.creator_id
            WHERE 
                sd.status = 'Approved'
        '''
        params = []

        full_query = f'''
            SELECT * FROM ({query}) AS combined_offers
            WHERE 1=1
        '''

        if keyword != '%':
            full_query += '''
                AND (name ILIKE %s
                OR bio ILIKE %s
                OR package_name ILIKE %s
                OR description ILIKE %s)
            '''
            params.extend([keyword] * 4)

        if content_formats:
            full_query += '''
                AND content_format = ANY(%s)
            '''
            params.append(content_formats)

        if platforms:
            full_query += '''
                AND EXISTS (
                    SELECT 1
                    FROM json_array_elements_text(platforms::json) AS platform
                    WHERE platform = ANY(%s)
                )
            '''
            params.append(platforms)

        if topics:
            full_query += '''
                AND EXISTS (
                    SELECT 1
                    FROM json_array_elements_text(topics::json) AS topic
                    WHERE topic = ANY(%s)
                )
            '''
            params.append(topics)

        if audience_targets:
            full_query += '''
                AND EXISTS (
                    SELECT 1
                    FROM json_array_elements_text(audience_target::json) AS target
                    WHERE target = ANY(%s)
                )
            '''
            params.append(audience_targets)

        if gifting_invite_required:
            full_query += '''
                AND gifting_invite_required = %s
            '''
            params.append(gifting_invite_required)

        if min_followers is not None:
            full_query += " AND followers_count >= %s"
            params.append(min_followers)

        if max_followers is not None:
            full_query += " AND followers_count <= %s"
            params.append(max_followers)

        if min_bid is not None:
            full_query += " AND (price >= %s OR min_bid >= %s)"
            params.append(min_bid)
            params.append(min_bid)

        if max_bid is not None:
            full_query += " AND (price <= %s OR min_bid <= %s)"
            params.append(max_bid)
            params.append(max_bid)

        if projected_views:
            full_query += " AND projected_views = ANY(%s)"
            params.append(projected_views)

        full_query += " ORDER BY followers_count DESC"

        app.logger.debug(f"Executing query: {full_query} with params: {params}")
        cursor.execute(full_query, params)
        results = cursor.fetchall()

        for result in results:
            try:
                if isinstance(result['social_links'], str):
                    result['social_links'] = json.loads(result['social_links'])
                elif result['social_links'] is None:
                    result['social_links'] = []
                # Ensure social_links has followersCount
                result['social_links'] = [
                    link for link in result['social_links']
                    if isinstance(link, dict) and 'platform' in link and 'followersCount' in link
                ]
                for link in result['social_links']:
                    if 'followersCount' not in link or link['followersCount'] is None:
                        link['followersCount'] = 0
                        app.logger.warning(f"Missing followersCount for platform {link.get('platform')} in creator_id {result['creator_id']}")
            except json.JSONDecodeError as e:
                app.logger.error(f"Failed to parse social_links for creator_id {result['creator_id']}: {str(e)}")
                result['social_links'] = []

            try:
                if isinstance(result['niche'], str):
                    result['niche'] = json.loads(result['niche']) if result['niche'].startswith('[') else result['niche'].split(',')
                elif result['niche'] is None:
                    result['niche'] = []
            except (json.JSONDecodeError, ValueError) as e:
                app.logger.error(f"Failed to parse niche for creator_id {result['creator_id']}: {str(e)}")
                result['niche'] = []

            try:
                if isinstance(result['regions'], str):
                    result['regions'] = json.loads(result['regions']) if result['regions'].startswith('[') else result['regions'].split(',')
                elif result['regions'] is None:
                    result['regions'] = []
            except (json.JSONDecodeError, ValueError) as e:
                app.logger.error(f"Failed to parse regions for creator_id {result['creator_id']}: {str(e)}")
                result['regions'] = []

            try:
                if isinstance(result['platforms'], str):
                    result['platforms'] = json.loads(result['platforms']) if result['platforms'].startswith('[') else result['platforms'].split(',')
                elif result['platforms'] is None:
                    result['platforms'] = []
            except (json.JSONDecodeError, ValueError) as e:
                app.logger.error(f"Failed to parse platforms for creator_id {result['creator_id']}: {str(e)}")
                result['platforms'] = []

            try:
                if isinstance(result['topics'], str):
                    result['topics'] = json.loads(result['topics']) if result['topics'].startswith('[') else result['topics'].split(',')
                elif result['topics'] is None:
                    result['topics'] = []
            except (json.JSONDecodeError, ValueError) as e:
                app.logger.error(f"Failed to parse topics for creator_id {result['creator_id']}: {str(e)}")
                result['topics'] = []

            try:
                if isinstance(result['audience_target'], str):
                    result['audience_target'] = json.loads(result['audience_target']) if result['audience_target'].startswith('[') else result['audience_target'].split(',')
                elif result['audience_target'] is None:
                    result['audience_target'] = []
            except (json.JSONDecodeError, ValueError) as e:
                app.logger.error(f"Failed to parse audience_target for creator_id {result['creator_id']}: {str(e)}")
                result['audience_target'] = []

            # Normalize snippet_url (simple check without re)
            if 'snippet_url' in result and (result['snippet_url'] is None or 
                                          isinstance(result['snippet_url'], str) and 
                                          result['snippet_url'].strip() == ''):
                result['snippet_url'] = None
                app.logger.debug(f"Normalized empty snippet_url to null for offer_id {result['offer_id']}")

        conn.close()
        app.logger.info(f"Fetched {len(results)} active offers")
        return jsonify(results), 200
    except Exception as e:
        app.logger.error(f"Error fetching creator offers: {str(e)}")
        return jsonify({'error': str(e)}), 500

# Route to create a new offer
@app.route('/create-offer', methods=['POST'])
def create_offer():
    try:
        creator_id = session.get("creator_id")  # ✅ Get from session

        if not creator_id:
            print("🚨 ERROR: Creator ID is missing from session!")
            return jsonify({"error": "Unauthorized: Creator ID missing from session"}), 403

        data = request.get_json()

        package_name = data.get("package_name")
        platforms = data.get("platforms")
        content_type = data.get("content_type")
        price = data.get("price")
        description = data.get("description")
        quantity = data.get("quantity", 1)

        conn = get_db_connection()
        cursor = conn.cursor()

        cursor.execute('''
            INSERT INTO packages 
            (creator_id, package_name, platforms, content_type, price, description, quantity, created_at, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, NOW(), NOW())
        ''', (creator_id, package_name, platform, content_type, price, description, quantity))

        conn.commit()
        cursor.close()
        conn.close()

        print(f"🟢 Offer created successfully for creator_id={creator_id}")
        return jsonify({"message": "Offer created successfully!"}), 201

    except Exception as e:
        print(f"🔥 Error creating offer: {e}")
        return jsonify({"error": str(e)}), 500





@app.route('/creators/<int:id>', methods=['GET'])
def get_creator_by_id(id):
    try:
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)

        cursor.execute('''
            SELECT id, username, bio, followers_count, platforms, image_profile, social_links,
                   total_posts, total_views, total_likes, total_comments, total_shares, portfolio_links,
                   engagement_rate, niche, regions, primary_age_range, top_locations,
                   (SELECT COUNT(*) FROM bookings WHERE creator_id = %s AND status = 'Completed') AS collaborations_count
            FROM creators
            WHERE id = %s
        ''', (id, id))
        creator = cursor.fetchone()

        if not creator:
            return jsonify({'error': 'Creator not found'}), 404

        # Parse JSON fields
        creator['social_links'] = json.loads(creator['social_links']) if creator['social_links'] else []
        creator['portfolio_links'] = json.loads(creator['portfolio_links']) if creator['portfolio_links'] else []

        conn.close()
        return jsonify(creator), 200
    except Exception as e:
        app.logger.error(f"Error fetching creator profile {id}: {str(e)}")
        return jsonify({'error': str(e)}), 500


@app.route('/creators/<int:creator_id>/offers', methods=['GET'])
def get_offers_by_creator(creator_id):
    try:
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        query = '''
            SELECT 
                p.id AS offer_id,
                p.package_name,
                p.price,
                p.content_type,
                NULL AS deliverables,
                p.description,
                NULL AS frequency,
                p.status
            FROM 
                packages p
            WHERE 
                p.creator_id = %s AND p.status = 'active'
            UNION
            SELECT 
                sp.id AS offer_id,
                sp.package_name,
                sp.price,
                NULL AS content_type,
                sp.deliverables,
                sp.description,
                sp.frequency,
                sp.status
            FROM 
                creator_subscription_packages sp
            WHERE 
                sp.creator_id = %s AND sp.status = 'active'
        '''
        cursor.execute(query, (creator_id, creator_id))
        results = cursor.fetchall()

        conn.close()
        app.logger.info(f"Fetched {len(results)} active offers for creator {creator_id}: {results}")
        return jsonify(results), 200
    except Exception as e:
        app.logger.error(f"Error fetching offers for creator {creator_id}: {str(e)}")
        return jsonify({'error': str(e)}), 500




@app.route('/upload-logo', methods=['POST'])
def upload_logo():
    try:
        if 'brandLogo' not in request.files:
            return jsonify({'error': 'No logo file part'}), 400

        file = request.files['brandLogo']

        if file.filename == '':
            return jsonify({'error': 'No selected file'}), 400

        if file and allowed_file(file.filename):
            filename = secure_filename(file.filename)
            file_path = os.path.join(app.config['UPLOAD_FOLDER'], filename)
            file.save(file_path)

            # Save file path in your database (assuming SQLAlchemy)
            # For now, return a success message with the file path
            return jsonify({'message': 'File uploaded successfully', 'file_path': file_path}), 200

        return jsonify({'error': 'Invalid file type'}), 400
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    

# Total Active Campaigns
@app.route('/analytics/total_active_campaigns', methods=['GET'])
def total_active_campaigns():
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        
        cursor.execute("SELECT COUNT(*) FROM campaigns WHERE status = 'active'")
        total_active_campaigns = cursor.fetchone()[0]
        
        conn.close()
        
        return jsonify({"total_active_campaigns": total_active_campaigns}), 200
    except Exception as e:
        app.logger.error(f"Error fetching total active campaigns: {str(e)}")
        return jsonify({"error": "Failed to fetch total active campaigns"}), 500

# Total Creator Applications
@app.route('/analytics/total_creator_applications', methods=['GET'])
def total_creator_applications():
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        
        cursor.execute("SELECT COUNT(*) FROM campaign_applications")
        total_creator_applications = cursor.fetchone()[0]
        
        conn.close()
        
        return jsonify({"total_creator_applications": total_creator_applications}), 200
    except Exception as e:
        app.logger.error(f"Error fetching total creator applications: {str(e)}")
        return jsonify({"error": "Failed to fetch total creator applications"}), 500

# Total Creators Booked
@app.route('/analytics/total_creators_booked', methods=['GET'])
def total_creators_booked():
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        
        cursor.execute("SELECT COUNT(DISTINCT creator_id) FROM campaign_applications WHERE status = 'booked'")
        total_creators_booked = cursor.fetchone()[0]
        
        conn.close()
        
        return jsonify({"total_creators_booked": total_creators_booked}), 200
    except Exception as e:
        app.logger.error(f"Error fetching total creators booked: {str(e)}")
        return jsonify({"error": "Failed to fetch total creators booked"}), 500


    finally:
        if cursor:
            cursor.close()
        if conn:
            conn.close()


    
    try:
        # Example stats query, adjust according to your actual schema and stats needs
        cursor.execute(
            '''
            SELECT 
                COUNT(*) AS total_requests,
                SUM(CASE WHEN status = 'approved' THEN 1 ELSE 0 END) AS approved_requests,
                SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END) AS pending_requests,
                SUM(CASE WHEN status = 'rejected' THEN 1 ELSE 0 END) AS rejected_requests
            FROM collaboration_requests
            WHERE creator_id = %s
            ''', 
            (creator_id,)
        )
        stats = cursor.fetchone()
        return stats

    except Exception as e:
        print(f"Error fetching collaboration stats: {e}")
        return None

    finally:
        conn.close()

def query_to_fetch_recent_requests(creator_id):
    conn = get_db_connection()
    cursor = conn.cursor(cursor_factory=RealDictCursor)
    
    try:
        # Fetch 6 most recent collaboration requests for the creator
        cursor.execute(
            '''
            SELECT cr.id, cr.status, cr.created_at, b.name AS brand_name, cr.content_brief
            FROM collaboration_requests cr
            JOIN brands b ON cr.brand_id = b.id
            WHERE cr.creator_id = %s
            ORDER BY cr.created_at DESC
            LIMIT 6;
            ''', 
            (creator_id,)
        )
        requests = cursor.fetchall()
        return requests

    except Exception as e:
        print(f"Error fetching recent collaboration requests: {e}")
        return None

    finally:
        conn.close()


def query_to_fetch_submission_metrics(creator_id):
    conn = get_db_connection()
    cursor = conn.cursor(cursor_factory=RealDictCursor)
    
    try:
        cursor.execute('''
            SELECT 
                COUNT(*) AS total_requests,
                SUM(CASE WHEN status = 'accepted' THEN 1 ELSE 0 END) AS accepted_requests,
                SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END) AS pending_requests,
                SUM(CASE WHEN status = 'declined' THEN 1 ELSE 0 END) AS declined_requests,
                SUM(CASE WHEN status = 'waiting_for_information' THEN 1 ELSE 0 END) AS waiting_requests
            FROM collaboration_requests
            WHERE creator_id = %s
        ''', (creator_id,))
        
        stats = cursor.fetchone()
        return stats
    except Exception as e:
        print(f"Error fetching submission metrics: {e}")
        return {}
    finally:
        conn.close()

@app.route('/bookings', methods=['POST', 'OPTIONS'])
def create_booking():
    if request.method == 'OPTIONS':
        response = jsonify({"message": "CORS preflight successful"})
        response.headers['Access-Control-Allow-Origin'] = 'http://localhost:3000'
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        response.headers['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
        return response, 200

    data = request.json
    print("📌 Received Booking Data:", data)

    creator_id = data.get('creator_id')
    brand_id = data.get('brand_id')
    offer_id = data.get('offer_id')
    promotion_date = data.get('promotion_date')
    product_name = data.get('product_name')
    product_link = data.get('product_link')
    brief = data.get('brief')
    free_sample = data.get('free_sample', False)
    payment_method = data.get('payment_method', '').lower()
    transaction_id = data.get('transaction_id')
    bid_amount = data.get('bid_amount')
    offer_price = data.get('offer_price')

    session_brand_id = session.get('brand_id')
    if not session_brand_id:
        print("❌ No brand ID in session")
        return jsonify({"error": "Unauthorized: Must be logged in as a brand"}), 403
    if brand_id != session_brand_id:
        print(f"⚠️ Overriding provided brand_id {brand_id} with session brand_id {session_brand_id}")
        brand_id = session_brand_id

    required_fields = [creator_id, brand_id, promotion_date, product_name, product_link, brief, payment_method]
    if not all(required_fields):
        missing = [k for k, v in data.items() if v is None and k in ['creator_id', 'brand_id', 'promotion_date', 'product_name', 'product_link', 'brief', 'payment_method']]
        print(f"❌ Missing required fields: {missing}")
        return jsonify({"error": f"All fields are required, missing: {missing}"}), 400

    valid_payment_methods = ['stripe', 'paypal']
    if payment_method not in valid_payment_methods:
        print(f"❌ Invalid Payment Method: {payment_method}")
        return jsonify({"error": "Invalid payment method"}), 400

    try:
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        booking_type = "One-off Partnership" if offer_id else "Sponsor"
        final_price = float(offer_price) if offer_price is not None and offer_id else None
        final_bid_amount = float(bid_amount) if bid_amount is not None and not offer_id else None

        if offer_id:
            cursor.execute("SELECT id, price FROM packages WHERE id = %s", (offer_id,))
            offer = cursor.fetchone()
            if not offer:
                print(f"🚨 Offer ID {offer_id} does not exist in the database!")
                conn.close()
                return jsonify({"error": "Invalid offer details"}), 400
            print(f"✅ Offer ID {offer_id} found with price: {offer['price']}")
            final_price = final_price if final_price is not None else offer['price']

        cursor.execute(
            '''
            INSERT INTO bookings (
                creator_id, brand_id, offer_id, promotion_date, product_name, product_link, 
                brief, free_sample, payment_method, payment_status, payment_hold_status, 
                content_status, transaction_id, bid_amount, type, price
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id, status, created_at, payment_status, payment_hold_status, content_status, bid_amount, type, price
            ''',
            (creator_id, brand_id, offer_id, promotion_date, product_name, product_link, 
             brief, free_sample, payment_method, 'Pending', 'On Hold', 'Pending', transaction_id, 
             final_bid_amount, booking_type, final_price)
        )

        booking = cursor.fetchone()

        # Get creator's user_id
        cursor.execute('SELECT user_id FROM creators WHERE id = %s', (creator_id,))
        creator = cursor.fetchone()
        if creator:
            create_notification(
                user_id=creator['user_id'],
                user_role='creator',
                event_type='NEW_BOOKING',
                message=f"New booking received for {product_name}",
                data={'booking_id': booking['id'], 'product_name': product_name},
                send_email=True
            )

        conn.commit()
        conn.close()
        print(f"✅ Booking Created: ID {booking['id']}, Type: {booking['type']}, Price: {booking['price']}, Bid: {booking['bid_amount']}")
        return jsonify({
            "message": "Booking created successfully",
            "booking_id": booking['id'],
            "status": booking['status'],
            "created_at": booking['created_at'].isoformat(),
            "payment_status": booking['payment_status'],
            "payment_hold_status": booking['payment_hold_status'],
            "content_status": booking['content_status'],
            "bid_amount": booking['bid_amount'],
            "type": booking['type'],
            "price": booking['price']
        }), 201

    except Exception as e:
        logger.error(f"Error creating booking: {e}")
        print(f"🔥 ERROR creating booking: {str(e)}")
        return jsonify({"error": str(e)}), 500

@app.route('/create-stripe-payment', methods=['POST', 'OPTIONS'])
def create_stripe_payment():
    if request.method == 'OPTIONS':
        response = jsonify({"message": "CORS preflight successful"})
        response.headers['Access-Control-Allow-Origin'] = 'http://localhost:3000'
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        response.headers['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
        return response, 200

    try:
        brand_id = session.get('brand_id')
        if not brand_id:
            app.logger.error("No brand ID in session")
            return jsonify({"error": "Unauthorized: No brand ID in session"}), 403

        data = request.json
        amount = data.get('amount')  # In cents (e.g., 50000 for €500)
        creator_id = data.get('creator_id')
        booking_id = data.get('booking_id')
        booking_type = data.get('booking_type')

        missing = [k for k in ['amount', 'creator_id', 'booking_id'] if data.get(k) is None]
        if missing:
            app.logger.error(f"Missing required parameters: {missing}")
            return jsonify({"error": f"Missing required parameters: {', '.join(missing)}"}), 400

        conn = get_db_connection()
        conn.autocommit = False
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        try:
            # Fetch booking details
            cursor.execute(
                '''
                SELECT id, bid_amount, brand_id, status, content_status, payment_status, price, transaction_id
                FROM bookings 
                WHERE id = %s AND brand_id = %s
                ''',
                (booking_id, brand_id)
            )
            booking = cursor.fetchone()
            if not booking:
                conn.rollback()
                return jsonify({"error": "Booking not found or not authorized"}), 404

            # Validate booking type (Sponsor or Campaign Invite)
            if booking_type not in ['Sponsor', 'Campaign Invite']:
                conn.rollback()
                return jsonify({"error": "Invalid booking type for payment"}), 400

            # Ensure content_status is Published
            if booking['content_status'] != 'Published':
                conn.rollback()
                return jsonify({"error": "Payment can only be initiated for Published bookings"}), 400

            # Check payment status
            if booking['payment_status'] == 'Completed':
                conn.rollback()
                return jsonify({"error": "Payment already completed"}), 400

            if booking['payment_status'] not in ['On Hold', 'Pending']:
                conn.rollback()
                return jsonify({"error": f"Payment status must be On Hold or Pending, current: {booking['payment_status']}"}), 400

            # Validate amount (use bid_amount for Sponsor bookings)
            expected_amount = booking['bid_amount']
            if expected_amount is None or int(expected_amount * 100) != amount:
                conn.rollback()
                return jsonify({"error": "Amount mismatch with booking bid_amount"}), 400

            # Calculate commission (15%)
            commission_rate = 0.15
            commission_amount = int(amount * commission_rate)  # In cents

            # Fetch creator's Stripe connected account
            cursor.execute('SELECT stripe_account_id FROM creators WHERE id = %s', (creator_id,))
            creator = cursor.fetchone()
            if not creator or not creator['stripe_account_id']:
                conn.rollback()
                return jsonify({"error": "Creator's payment account not set up"}), 400

            # Create Stripe PaymentIntent with application fee only
            intent = stripe.PaymentIntent.create(
                amount=amount,
                currency='eur',
                payment_method_types=['card'],
                metadata={'booking_id': booking_id, 'creator_id': creator_id, 'brand_id': brand_id, 'booking_type': booking_type},
                transfer_data={
                    'destination': creator['stripe_account_id']
                },
                application_fee_amount=commission_amount
            )

            # Update booking with transaction_id, payment_status, and platform_fee
            cursor.execute(
                '''
                UPDATE bookings
                SET payment_status = 'Pending',
                    transaction_id = %s,
                    platform_fee = %s,
                    updated_at = NOW()
                WHERE id = %s AND brand_id = %s
                RETURNING payment_status, transaction_id, platform_fee
                ''',
                (intent.id, commission_amount / 100.0, booking_id, brand_id)
            )
            updated_booking = cursor.fetchone()
            if not updated_booking:
                conn.rollback()
                return jsonify({"error": "Failed to update booking"}), 500

            app.logger.info(f"Booking {booking_id} payment initiated: payment_status={updated_booking['payment_status']}, transaction_id={updated_booking['transaction_id']}, platform_fee={updated_booking['platform_fee']}")

            conn.commit()
            return jsonify({"client_secret": intent.client_secret}), 200

        finally:
            cursor.close()
            if not conn.closed:
                conn.close()

    except stripe.error.StripeError as e:
        app.logger.error(f"Stripe error creating payment for booking {booking_id}: {str(e)}")
        return jsonify({"error": f"Stripe error: {str(e)}"}), 400
    except Exception as e:
        app.logger.error(f"Error creating Stripe payment for booking {booking_id}: {str(e)}")
        return jsonify({"error": str(e)}), 500


@app.route('/confirm-content/<int:booking_id>', methods=['PUT'])
def confirm_content(booking_id):
    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        # ✅ Update content status to "Published"
        cursor.execute("UPDATE bookings SET content_status = 'Published' WHERE id = %s RETURNING id", (booking_id,))
        updated_booking = cursor.fetchone()

        if not updated_booking:
            return jsonify({"error": "Booking not found"}), 404

        conn.commit()
        cursor.close()
        conn.close()

        return jsonify({"message": "Content marked as published", "booking_id": booking_id}), 200

    except Exception as e:
        app.logger.error(f"Error confirming content: {e}")
        return jsonify({"error": "Internal server error"}), 500

# ✅ Creator submits content
@app.route('/submit-content/<int:booking_id>', methods=['POST'])
def submit_content(booking_id):
    try:
        creator_id = session.get('creator_id')
        if not creator_id:
            app.logger.error("Unauthorized: No creator_id in session")
            return jsonify({"error": "Unauthorized: Please log in as a creator"}), 403

        content_link = request.form.get('content_link')
        submission_notes = request.form.get('submission_notes', '')
        file = request.files.get('file')

        if not content_link and not file:
            app.logger.error(f"No content link or file provided for booking {booking_id}")
            return jsonify({"error": "Please provide either a content link or a file"}), 400

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        cursor.execute('''
            SELECT b.status, b.content_status, b.creator_id, b.brand_id, b.product_name,
                   c.user_id AS creator_user_id, br.user_id AS brand_user_id, c.username AS creator_username
            FROM bookings b
            JOIN creators c ON b.creator_id = c.id
            JOIN brands br ON b.brand_id = br.id
            WHERE b.id = %s AND b.creator_id = %s
        ''', (booking_id, creator_id))
        booking = cursor.fetchone()

        if not booking:
            conn.close()
            app.logger.error(f"Booking {booking_id} not found for creator {creator_id}")
            return jsonify({"error": "Booking not found or you are not authorized to submit content for this booking"}), 404

        file_url = None
        if file:
            if not allowed_file(file.filename):
                conn.close()
                app.logger.error(f"Invalid file type: {file.filename}")
                return jsonify({"error": "Invalid file type. Allowed types: png, jpg, jpeg, pdf, txt, mp4, mov, webm, avi"}), 400
            file_url = upload_file_to_supabase(file, "creators")
            if not file_url:
                conn.close()
                app.logger.error("Failed to upload file to Supabase")
                return jsonify({"error": "Failed to upload file. Please try again."}), 500

        current_status = booking.get('content_status') or booking.get('status')
        if current_status in ['Confirmed', 'Revision Requested']:
            new_status = "Draft Submitted"
        elif current_status == 'Approved':
            new_status = "Published"
        else:
            conn.close()
            app.logger.error(f"Cannot submit content for booking {booking_id} in status {current_status}")
            return jsonify({"error": f"Cannot submit content in the current status: {current_status}"}), 400

        cursor.execute(''' 
            UPDATE bookings 
            SET content_status = %s, content_link = %s, content_file_url = %s, 
                submission_notes = %s, updated_at = NOW()
            WHERE id = %s
            RETURNING updated_at
        ''', (new_status, content_link, file_url, submission_notes, booking_id))

        updated_booking = cursor.fetchone()
        if not updated_booking:
            conn.rollback()
            conn.close()
            app.logger.error(f"Failed to update booking {booking_id}")
            return jsonify({"error": "Failed to update booking. Please try again."}), 500

        # Notify creator
        try:
            create_notification(
                user_id=booking['creator_user_id'],
                user_role='creator',
                event_type='CONTENT_SUBMITTED',
                data={
                    'booking_id': booking_id,
                    'product_name': booking['product_name'],
                    'status': new_status
                },
                should_send_email=True
            )
        except Exception as e:
            app.logger.error(f"Failed to send creator notification for booking {booking_id}: {str(e)}")
            # Continue execution despite notification failure

        # Notify brand
        try:
            create_notification(
                user_id=booking['brand_user_id'],
                user_role='brand',
                event_type='CONTENT_SUBMITTED',
                data={
                    'booking_id': booking_id,
                    'product_name': booking['product_name'],
                    'creator_username': booking['creator_username'],
                    'status': new_status
                },
                should_send_email=True
            )
        except Exception as e:
            app.logger.error(f"Failed to send brand notification for booking {booking_id}: {str(e)}")
            # Continue execution despite notification failure

        conn.commit()
        app.logger.info(f"✅ Content submitted for booking {booking_id} by creator {creator_id}, status: {new_status}")
        conn.close()
        return jsonify({
            "message": f"Content submitted successfully, status updated to {new_status}",
            "updated_at": updated_booking['updated_at']
        }), 200
    except Exception as e:
        app.logger.error(f"🔥 Error submitting content for booking {booking_id}: {str(e)}")
        if 'conn' in locals():
            conn.rollback()
            conn.close()
        return jsonify({"error": f"An error occurred: {str(e)}. Please try again or contact support."}), 500

# ✅ Brand approves content
@app.route('/approve-content/<int:booking_id>', methods=['POST'])
def approve_content(booking_id):
    try:
        brand_id = session.get('brand_id')
        if not brand_id:
            app.logger.error("Unauthorized: No brand_id in session")
            return jsonify({"error": "Unauthorized"}), 403

        data = request.json or {}
        app.logger.debug(f"Received review request for booking {booking_id}: {data}")
        action = data.get('action', 'approve')
        revision_notes = data.get('revision_notes', '')

        if action not in ['approve', 'request_revision']:
            app.logger.error(f"Invalid action for booking {booking_id}: {action}")
            return jsonify({"error": "Invalid action"}), 400

        if action == 'request_revision' and not revision_notes:
            app.logger.error(f"Revision notes required for request-revision on booking {booking_id}")
            return jsonify({"error": "Revision notes are required when requesting revisions"}), 400

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        # Fetch booking details with user IDs
        cursor.execute('''
            SELECT b.id, b.brand_id, b.creator_id, b.content_status, b.product_name,
                   c.user_id AS creator_user_id, br.user_id AS brand_user_id,
                   c.username AS creator_username
            FROM bookings b
            JOIN creators c ON b.creator_id = c.id
            JOIN brands br ON b.brand_id = br.id
            WHERE b.id = %s AND b.brand_id = %s
        ''', (booking_id, brand_id))
        booking = cursor.fetchone()

        if not booking:
            conn.close()
            app.logger.error(f"Booking {booking_id} not found or not authorized for brand {brand_id}")
            return jsonify({"error": "Booking not found or not authorized"}), 404

        # Allow only "Submitted" or "Draft Submitted" for review
        if booking['content_status'] not in ['Submitted', 'Draft Submitted']:
            conn.close()
            app.logger.error(f"Cannot review content for booking {booking_id} in status {booking['content_status']}")
            return jsonify({"error": "Content cannot be reviewed in the current status"}), 400

        # Determine new status
        new_status = 'Approved' if action == 'approve' else 'Revision Requested'

        # Update booking
        cursor.execute('''
            UPDATE bookings 
            SET status = %s,  -- Sync status with content_status
                content_status = %s,
                revision_notes = %s,
                updated_at = NOW()
            WHERE id = %s
            RETURNING updated_at
        ''', (new_status, new_status, revision_notes if action == 'request_revision' else None, booking_id))

        updated_booking = cursor.fetchone()
        if not updated_booking:
            conn.rollback()
            conn.close()
            app.logger.error(f"Failed to update booking {booking_id}")
            return jsonify({"error": "Booking not found"}), 404

         # Send notifications
        if action == 'approve':
            app.logger.info(f"Preparing approval notifications for booking {booking_id}")
            # Notify creator
            try:
                create_notification(
                    user_id=booking['creator_user_id'],
                    user_role='creator',
                    event_type='CONTENT_APPROVED',
                    data={
                        'booking_id': booking_id,
                        'product_name': booking['product_name']
                    },
                    should_send_email=True
                )
            except Exception as e:
                app.logger.error(f"Failed to send creator notification for booking {booking_id}: {str(e)}")
                # Continue execution despite notification failure

            # Notify brand
            try:
                create_notification(
                    user_id=booking['brand_user_id'],
                    user_role='brand',
                    event_type='CONTENT_APPROVED_CONFIRMATION',
                    data={
                        'booking_id': booking_id,
                        'product_name': booking['product_name'],
                        'creator_username': booking['creator_username']
                    },
                    should_send_email=True
                )
            except Exception as e:
                app.logger.error(f"Failed to send brand notification for booking {booking_id}: {str(e)}")
                # Continue execution despite notification failure
        elif action == 'request_revision':
            app.logger.info(f"Preparing revision notification for booking {booking_id}, creator_user_id: {booking['creator_user_id']}")
            if not booking['creator_user_id']:
                app.logger.error(f"No creator_user_id found for booking {booking_id}")
            else:
                # Notify creator
                try:
                    create_notification(
                        user_id=booking['creator_user_id'],
                        user_role='creator',
                        event_type='CONTENT_REVISION_REQUESTED',
                        data={
                            'booking_id': booking_id,
                            'product_name': booking['product_name'],
                            'revision_notes': revision_notes
                        },
                        should_send_email=True
                    )
                except Exception as e:
                    app.logger.error(f"Failed to send creator revision notification for booking {booking_id}: {str(e)}")
                    # Continue execution despite notification failure

        conn.commit()
        app.logger.info(f"✅ Booking {booking_id} content {action}d: new_status={new_status}")
        conn.close()
        return jsonify({"message": f"Content {action}d"}), 200
    except Exception as e:
        app.logger.error(f"🔥 Error processing content for booking {booking_id}: {str(e)}")
        if 'conn' in locals():
            conn.rollback()
            conn.close()
        return jsonify({"error": str(e)}), 500


# ❌ Brand rejects content
@app.route('/reject-content/<int:booking_id>', methods=['POST'])
def reject_content(booking_id):
    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        # Update content_status to "Rejected"
        cursor.execute('''
            UPDATE bookings
            SET content_status = 'Rejected'
            WHERE id = %s
        ''', (booking_id,))

        conn.commit()
        cursor.close()
        conn.close()

        return jsonify({"message": "Content rejected, creator needs to resubmit"}), 200

    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/release-payment/<int:booking_id>', methods=['POST'])
def release_payment(booking_id):
    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        # ✅ Fetch booking details
        cursor.execute("SELECT creator_id, payment_hold_status FROM bookings WHERE id = %s", (booking_id,))
        booking = cursor.fetchone()

        if not booking:
            return jsonify({"error": "Booking not found"}), 404
        
        creator_id, payment_hold_status = booking

        if payment_hold_status != "On Hold":
            return jsonify({"error": "Payment has already been released"}), 400

        # ✅ Update payment status to "Released"
        cursor.execute("UPDATE bookings SET payment_hold_status = 'Released' WHERE id = %s", (booking_id,))
        conn.commit()

        cursor.close()
        conn.close()

        return jsonify({"message": "Payment released to creator", "creator_id": creator_id}), 200

    except Exception as e:
        app.logger.error(f"Error releasing payment: {e}")
        return jsonify({"error": "Internal server error"}), 500

@app.route('/bookings/<int:booking_id>', methods=['PUT'])
def update_booking(booking_id):
    try:
        data = request.get_json()
        app.logger.info(f"📌 Updating booking ID {booking_id} with data: {data}")

        # Validate session
        if 'user_id' not in session or 'brand_id' not in session:
            app.logger.warning(f"Unauthorized update attempt: session={sorted(session.keys())}")
            return jsonify({'error': 'Unauthorized'}), 403

        # Validate required fields
        required_fields = ['payment_method', 'payment_status']
        missing_fields = [field for field in required_fields if field not in data or data[field] is None]
        if missing_fields:
            return jsonify({'error': f'Missing required fields: {", ".join(missing_fields)}'}), 400

        # Extract fields
        transaction_id = data.get('transaction_id')
        payment_method = data['payment_method']
        payment_status = data['payment_status']
        status = data.get('status', 'Confirmed')
        content_status = data.get('content_status', 'Confirmed')

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        # Verify booking exists and belongs to the brand
        cursor.execute('SELECT * FROM bookings WHERE id = %s AND brand_id = %s', (booking_id, session['brand_id']))
        booking = cursor.fetchone()
        if not booking:
            conn.close()
            return jsonify({'error': 'Booking not found or unauthorized'}), 404

        # Update booking
        cursor.execute(
            '''
            UPDATE bookings
            SET 
                transaction_id = %s,
                payment_method = %s,
                payment_status = %s,
                status = %s,
                content_status = %s,
                updated_at = NOW()
            WHERE id = %s
            RETURNING *
            ''',
            (transaction_id, payment_method, payment_status, status, content_status, booking_id)
        )
        updated_booking = cursor.fetchone()

        if not updated_booking:
            conn.close()
            return jsonify({'error': 'Failed to update booking'}), 500

        conn.commit()
        conn.close()

        app.logger.info(f"✅ Booking {booking_id} updated successfully: {updated_booking}")
        return jsonify(updated_booking), 200
    except Exception as e:
        app.logger.error(f"🔥 Error updating booking {booking_id}: {str(e)}")
        return jsonify({'error': str(e)}), 500

@app.route('/bookings/<int:booking_id>/status', methods=['PUT'])
def update_booking_status(booking_id):
    try:
        user_id = session.get('user_id')
        user_role = session.get('user_role')
        if not user_id or not user_role:
            app.logger.error("No user_id or user_role in session")
            return jsonify({"error": "Unauthorized"}), 403

        data = request.json
        new_status = data.get("status")
        content_file_url = data.get("content_file_url")  # For content submission

        valid_statuses = [
            "Pending", "Confirmed", "In Progress", "Draft Submitted",
            "Under Review", "Revision Requested", "Approved", "Published",
            "Completed", "Canceled"
        ]
        if new_status and new_status not in valid_statuses:
            app.logger.error(f"Invalid status: {new_status}, expected one of {valid_statuses}")
            return jsonify({"error": "Invalid status"}), 400

        if not (new_status or content_file_url):
            app.logger.error("No valid fields provided for booking status update")
            return jsonify({"error": "Status or content_file_url is required"}), 400

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        # Fetch booking details
        cursor.execute(
            '''
            SELECT b.*, c.user_id AS creator_user_id, br.user_id AS brand_user_id
            FROM bookings b
            JOIN creators c ON b.creator_id = c.id
            JOIN brands br ON b.brand_id = br.id
            WHERE b.id = %s
            ''',
            (booking_id,)
        )
        booking = cursor.fetchone()
        if not booking:
            conn.close()
            app.logger.error(f"Booking {booking_id} not found")
            return jsonify({"error": "Booking not found"}), 404

        # Authorize user
        if user_role == 'creator' and str(booking['creator_user_id']) != str(user_id):
            conn.close()
            app.logger.error(f"Unauthorized: creator_user_id={booking['creator_user_id']} does not match user_id={user_id}")
            return jsonify({"error": "Unauthorized"}), 403
        if user_role == 'brand' and str(booking['brand_user_id']) != str(user_id):
            conn.close()
            app.logger.error(f"Unauthorized: brand_user_id={booking['brand_user_id']} does not match user_id={user_id}")
            return jsonify({"error": "Unauthorized"}), 403

        # Prepare update query
        update_fields = []
        update_values = []
        notification_message = None

        if new_status:
            update_fields.append("status = %s")
            update_fields.append("content_status = %s")
            update_values.extend([new_status, new_status])
            notification_message = f"Booking for {booking['product_name']} updated to {new_status}"
        if content_file_url:
            update_fields.append("content_file_url = %s")
            update_values.append(content_file_url)
            # Set status to "Draft Submitted" if not explicitly provided
            if not new_status:
                new_status = "Draft Submitted"
                update_fields.append("status = %s")
                update_fields.append("content_status = %s")
                update_values.extend([new_status, new_status])
            notification_message = f"New content submitted for booking #{booking_id}"

        update_fields.append("updated_at = %s")
        update_values.append(datetime.datetime.now())

        update_query = f'''
            UPDATE bookings
            SET {', '.join(update_fields)}
            WHERE id = %s
            RETURNING id, status, content_status, updated_at
        '''
        update_values.append(booking_id)

        cursor.execute(update_query, update_values)
        updated_booking = cursor.fetchone()

        if not updated_booking:
            conn.rollback()
            conn.close()
            app.logger.error(f"Failed to update booking {booking_id}")
            return jsonify({"error": "Failed to update booking"}), 500

        # Notify creator
        if notification_message:
            create_notification(
                user_id=booking['creator_user_id'],
                user_role='creator',
                event_type='BOOKING_STEP_UPDATE',
                message=notification_message,
                data={'booking_id': booking_id, 'status': new_status or 'Draft Submitted'},
                should_send_email=True
            )
            # Notify brand
            create_notification(
                user_id=booking['brand_user_id'],
                user_role='brand',
                event_type='BOOKING_STEP_UPDATE',
                message=notification_message,
                data={'booking_id': booking_id, 'status': new_status or 'Draft Submitted'},
                should_send_email=True
            )

        conn.commit()
        conn.close()

        logger.info(f"Booking {booking_id} updated successfully to status '{new_status or 'Draft Submitted'}'")
        return jsonify({
            "message": f"Booking updated successfully",
            "booking_id": updated_booking['id'],
            "status": updated_booking['status'],
            "content_status": updated_booking['content_status'],
            "updated_at": updated_booking['updated_at'].isoformat()
        }), 200
    except Exception as e:
        logger.error(f"Error updating booking {booking_id}: {str(e)}")
        if 'conn' in locals():
            conn.rollback()
            conn.close()
        return jsonify({"error": str(e)}), 500


@app.route('/bookings', methods=['GET'])
def get_bookings():
    try:
        creator_id = request.args.get('creator_id')
        brand_id = request.args.get('brand_id')
        status = request.args.get('status')
        search = request.args.get('search', '').strip()
        start_date = request.args.get('start_date')
        end_date = request.args.get('end_date')

        user_role = session.get('user_role')
        session_creator_id = session.get('creator_id')
        session_brand_id = session.get('brand_id')

        app.logger.debug(f"Session data: {sorted(session.keys())}")

        if not user_role:
            app.logger.error("Unauthorized: No user role in session")
            return jsonify({'error': 'Unauthorized: No user role in session'}), 403

        # Validate brand_id only for brand role
        if user_role == 'brand':
            if brand_id:
                if brand_id == 'undefined' or not brand_id.isdigit():
                    app.logger.warning(f"Invalid brand_id: {brand_id}")
                    return jsonify({'error': 'Invalid brand_id'}), 400
                brand_id = int(brand_id)
            elif session_brand_id:
                brand_id = session_brand_id
            else:
                app.logger.warning("No valid brand_id provided and no session brand_id")
                return jsonify({'error': 'Brand ID required'}), 400

        # Validate creator_id for creator role
        if user_role == 'creator':
            if creator_id:
                if creator_id == 'undefined' or not creator_id.isdigit():
                    app.logger.warning(f"Invalid creator_id: {creator_id}")
                    return jsonify({'error': 'Invalid creator_id'}), 400
                creator_id = int(creator_id)
            elif session_creator_id:
                creator_id = session_creator_id
            else:
                app.logger.warning("No valid creator_id provided and no session creator_id")
                return jsonify({'error': 'Creator ID required'}), 400

        valid_statuses = ["Pending", "Confirmed", "In Progress", "Draft Submitted", "Under Review", "Revision Requested", "Approved", "Published", "Completed", "Canceled"]
        if status and status not in valid_statuses:
            app.logger.error(f"Invalid status: {status}. Valid options: {valid_statuses}")
            return jsonify({'error': f"Invalid status. Valid options: {', '.join(valid_statuses)}"}), 400

        conn = get_db_connection()
        if not conn:
            app.logger.error("Database connection failed")
            return jsonify({'error': 'Database connection failed'}), 500
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        unread_count_condition = (
            "AND m.sender_type = 'creator'" if user_role == 'brand'
            else "AND m.sender_type = 'brand'" if user_role == 'creator'
            else ""
        )

        query = ''' 
            SELECT b.*, 
                   COALESCE(b.bid_amount, 0.0) AS bid_amount, 
                   COALESCE(b.type, 'Sponsor') AS type, 
                   b.price, 
                   c.username AS creator_name, 
                   c.image_profile AS creator_profile, 
                   p.package_name AS offer_name,
                   p.price AS offer_price, 
                   p.platform,
                   br.name AS brand_name,
                   br.logo AS brand_logo,
                   b.content_file_url AS file_url, 
                   b.submission_notes, 
                   b.revision_notes,
                   sd.description, 
                   sd.platforms, 
                   sd.audience_target AS audience_targets, 
                   sd.topics,
                   sd.bidding_deadline,
                   COALESCE((
                       SELECT COUNT(*) 
                       FROM messages m 
                       WHERE m.booking_id = b.id 
                       AND m.is_read = FALSE %s
                   ), 0) AS unread_count
            FROM bookings b
            LEFT JOIN creators c ON b.creator_id = c.id
            LEFT JOIN packages p ON b.offer_id = p.id
            LEFT JOIN brands br ON b.brand_id = br.id
            LEFT JOIN sponsor_drafts sd ON b.draft_id = sd.id
            WHERE b.type != 'Campaign Invite'
        ''' % unread_count_condition
        params = []

        if creator_id:
            query += ' AND b.creator_id = %s'
            params.append(creator_id)
        elif user_role == 'creator' and session_creator_id:
            query += ' AND b.creator_id = %s'
            params.append(session_creator_id)

        if brand_id:
            query += ' AND b.brand_id = %s'
            params.append(brand_id)
        elif user_role == 'brand' and session_brand_id:
            query += ' AND b.brand_id = %s'
            params.append(session_brand_id)

        if status:
            query += ' AND b.status = %s'
            params.append(status)

        if search:
            query += ''' 
                AND (c.username ILIKE %s OR p.package_name ILIKE %s OR br.name ILIKE %s)
            '''
            search_pattern = f"%{search}%"
            params.extend([search_pattern, search_pattern, search_pattern])

        if start_date and end_date:
            query += ' AND b.promotion_date BETWEEN %s AND %s'
            params.append(start_date)
            params.append(end_date)

        app.logger.debug(f"Executing bookings query: {query} with params: {params}")
        cursor.execute(query, params)
        bookings = cursor.fetchall()

        for booking in bookings:
            if 'updated_at' not in booking or booking['updated_at'] is None:
                booking['updated_at'] = booking.get('created_at') or datetime.now().isoformat()
                app.logger.warning(f"Booking {booking['id']} missing updated_at, using fallback: {booking['updated_at']}")
            # Safely convert bid_amount to float
            try:
                booking['bid_amount'] = float(booking['bid_amount'] or 0.0)
            except (ValueError, TypeError) as e:
                app.logger.warning(f"Invalid bid_amount for booking {booking['id']}: {booking['bid_amount']}, error: {str(e)}")
                booking['bid_amount'] = 0.0

        # Subscription handling for creators
        if user_role == 'creator' and creator_id:
            cursor.execute(''' 
                SELECT bs.id, bs.start_date, bs.end_date, bs.status, bs.total_cost, bs.duration_months,
                       bs.brand_id AS brand_id, bs.transaction_id, bs.payment_method,
                       csp.package_name, csp.deliverables AS base_deliverables, csp.frequency,
                       br.name AS brand_name, br.logo AS brand_logo,
                       COALESCE((
                           SELECT COUNT(*) 
                           FROM messages m 
                           WHERE m.subscription_id = bs.id 
                           AND m.is_read = FALSE 
                           AND m.sender_type = 'brand'
                       ), 0) AS unread_count,
                       (SELECT MAX(updated_at) 
                        FROM subscription_deliverables sd 
                        WHERE sd.subscription_id = bs.id) AS latest_deliverable_update
                FROM brand_subscriptions bs
                JOIN creator_subscription_packages csp ON bs.package_id = csp.id
                JOIN brands br ON bs.brand_id = br.id
                WHERE csp.creator_id = %s AND bs.status IN ('pending', 'active')
            ''', (creator_id,))
            subscriptions = cursor.fetchall()

            for sub in subscriptions:
                cursor.execute(''' 
                    SELECT type, platform, quantity, status, submission_index,
                           content_link, file_url, submission_notes
                    FROM subscription_deliverables
                    WHERE subscription_id = %s AND creator_id = %s
                    ORDER BY submission_index
                ''', (sub['id'], creator_id))
                submitted = cursor.fetchall()

                base_deliverables = sub.get('base_deliverables', []) or []
                if not isinstance(base_deliverables, list):
                    app.logger.warning(f"Invalid base_deliverables for subscription {sub['id']}: {base_deliverables}")
                    base_deliverables = []

                deliverable_status = {}
                for d in submitted:
                    key = (d.get('type', 'Unknown'), d.get('platform', 'Unknown'))
                    if key not in deliverable_status:
                        deliverable_status[key] = []
                    deliverable_status[key].append({
                        "type": d.get('type', 'Unknown'),
                        "platform": d.get('platform', 'Unknown'),
                        "status": d.get('status', 'Pending'),
                        "submission_index": d.get('submission_index', 0),
                        "content_link": d.get('content_link'),
                        "file_url": d.get('file_url'),
                        "submission_notes": d.get('submission_notes')
                    })

                deliverables = []
                for i, base in enumerate(base_deliverables):
                    key = (base.get('type', 'Unknown'), base.get('platform', 'Unknown'))
                    submitted_list = deliverable_status.get(key, [])
                    total_submitted = len(submitted_list)
                    quantity = base.get('quantity', 0)
                    remaining = quantity - total_submitted
                    status = "Delivered" if remaining <= 0 else ("Submitted" if total_submitted > 0 else "Pending")
                    deliverables.append({
                        "index": i,
                        "type": base.get('type', 'Unknown'),
                        "platform": base.get('platform', 'Unknown'),
                        "quantity": quantity,
                        "submitted": total_submitted,
                        "remaining": max(0, remaining),
                        "status": status,
                        "submissions": submitted_list
                    })

                sub['type'] = 'Subscription'
                sub['cost'] = float(sub['total_cost'] / (sub['duration_months'] or 1)) if sub.get('total_cost') else 0.0
                sub['deliverables'] = deliverables
                sub['updated_at'] = (
                    sub.get('latest_deliverable_update') or
                    sub.get('start_date') or
                    datetime.now().isoformat()
                )
                bookings.append(sub)

        # Subscription handling for brands (unchanged)
        elif user_role == 'brand' and brand_id:
            cursor.execute(''' 
                SELECT bs.id, bs.start_date, bs.end_date, bs.status, bs.total_cost, bs.duration_months,
                       bs.brand_id AS brand_id, bs.transaction_id, bs.payment_method,
                       csp.package_name, csp.deliverables AS base_deliverables, csp.frequency,
                       c.username AS creator_name, c.id AS creator_id, c.image_profile AS creator_profile,
                       COALESCE((
                           SELECT COUNT(*) 
                           FROM messages m 
                           WHERE m.subscription_id = bs.id 
                           AND m.is_read = FALSE 
                           AND m.sender_type = 'creator'
                       ), 0) AS unread_count,
                       (SELECT MAX(updated_at) 
                        FROM subscription_deliverables sd 
                        WHERE sd.subscription_id = bs.id) AS latest_deliverable_update
                FROM brand_subscriptions bs
                JOIN creator_subscription_packages csp ON bs.package_id = csp.id
                JOIN creators c ON csp.creator_id = c.id
                WHERE bs.brand_id = %s AND bs.status IN ('pending', 'active')
            ''', (brand_id,))
            subscriptions = cursor.fetchall()

            for sub in subscriptions:
                cursor.execute(''' 
                    SELECT type, platform, quantity, status, submission_index, content_link, file_url, submission_notes
                    FROM subscription_deliverables
                    WHERE subscription_id = %s
                    ORDER BY submission_index
                ''', (sub['id'],))
                submitted = cursor.fetchall()

                base_deliverables = sub.get('base_deliverables', []) or []
                if not isinstance(base_deliverables, list):
                    app.logger.warning(f"Invalid base_deliverables for subscription {sub['id']}: {base_deliverables}")
                    base_deliverables = []

                deliverable_status = {}
                for d in submitted:
                    key = (d.get('type', 'Unknown'), d.get('platform', 'Unknown'))
                    if key not in deliverable_status:
                        deliverable_status[key] = []
                    deliverable_status[key].append({
                        "type": d.get('type', 'Unknown'),
                        "platform": d.get('platform', 'Unknown'),
                        "status": d.get('status', 'Pending'),
                        "submission_index": d.get('submission_index', 0),
                        "content_link": d.get('content_link'),
                        "file_url": d.get('file_url'),
                        "submission_notes": d.get('submission_notes')
                    })

                deliverables = []
                for i, base in enumerate(base_deliverables):
                    key = (base.get('type', 'Unknown'), base.get('platform', 'Unknown'))
                    submitted_list = deliverable_status.get(key, [])
                    total_submitted = len(submitted_list)
                    quantity = base.get('quantity', 0)
                    remaining = quantity - total_submitted
                    status = "Delivered" if remaining <= 0 else ("Submitted" if total_submitted > 0 else "Pending")
                    deliverables.append({
                        "index": i,
                        "type": base.get('type', 'Unknown'),
                        "platform": base.get('platform', 'Unknown'),
                        "quantity": quantity,
                        "submitted": total_submitted,
                        "remaining": max(0, remaining),
                        "status": status,
                        "submissions": submitted_list
                    })

                sub['type'] = 'Subscription'
                sub['cost'] = float(sub['total_cost'] / (sub['duration_months'] or 1)) if sub.get('total_cost') else 0.0
                sub['deliverables'] = deliverables
                sub['updated_at'] = (
                    sub.get('latest_deliverable_update') or
                    sub.get('start_date') or
                    datetime.now().isoformat()
                )
                bookings.append(sub)

        app.logger.info(f"Bookings fetched: {len(bookings)} items: {[b['id'] for b in bookings]}")
        return jsonify(bookings), 200
    except Exception as e:
        app.logger.error(f"Error in get_bookings: {str(e)}")
        if 'conn' in locals() and not conn.closed:
            conn.close()
        return jsonify({'error': 'Internal server error', 'details': str(e)}), 500


@app.route('/bookings/<int:booking_id>', methods=['GET'])
def get_booking(booking_id):
    try:
        user_role = session.get('user_role')
        creator_id = session.get('creator_id')
        brand_id = session.get('brand_id')

        if not user_role:
            app.logger.error(f"Unauthorized access to booking {booking_id}: No user role in session")
            return jsonify({"error": "Unauthorized: No user role in session"}), 403

        if user_role not in ['creator', 'brand']:
            app.logger.error(f"Unauthorized access to booking {booking_id}: Invalid role {user_role}")
            return jsonify({"error": "Unauthorized: Invalid user role"}), 403

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        cursor.execute(''' 
                SELECT b.*,
                   COALESCE(b.bid_amount, 0) AS bid_amount,
                   COALESCE(b.platform_fee, b.bid_amount * 0.15, 0) AS platform_fee,
                   br.name AS brand_name,
                   br.logo AS brand_logo,
                   c.username AS creator_name,
                   c.image_profile AS creator_profile,
                   p.package_name AS offer_name,
                   p.price AS offer_price,
                   p.platform AS offer_platform,
                   sd.platforms AS sponsor_platforms,
                   b.platforms AS booking_platforms
            FROM bookings b
            LEFT JOIN brands br ON b.brand_id = br.id
            LEFT JOIN creators c ON b.creator_id = c.id
            LEFT JOIN packages p ON b.offer_id = p.id
            LEFT JOIN sponsor_drafts sd ON b.draft_id = sd.id
            WHERE b.id = %s
        ''', (booking_id,))
        booking = cursor.fetchone()

        if not booking:
            conn.close()
            app.logger.error(f"Booking {booking_id} not found")
            return jsonify({"error": "Booking not found"}), 404

        # Authorization check
        if user_role == 'creator' and booking['creator_id'] != creator_id:
            conn.close()
            app.logger.error(f"Creator {creator_id} not authorized for booking {booking_id}")
            return jsonify({"error": "Unauthorized: Booking does not belong to this creator"}), 403
        elif user_role == 'brand' and booking['brand_id'] != brand_id:
            conn.close()
            app.logger.error(f"Brand {brand_id} not authorized for booking {booking_id}")
            return jsonify({"error": "Unauthorized: Booking does not belong to this brand"}), 403

        # Normalize platforms
        platforms = []
        if booking['booking_platforms']:
            try:
                platforms = (
                    json.loads(booking['booking_platforms'])
                    if isinstance(booking['booking_platforms'], str)
                    else booking['booking_platforms']
                )
            except json.JSONDecodeError:
                app.logger.warning(f"Failed to parse booking_platforms for booking {booking_id}")
                platforms = []
        elif booking['sponsor_platforms']:
            try:
                platforms = (
                    json.loads(booking['sponsor_platforms'])
                    if isinstance(booking['sponsor_platforms'], str)
                    else booking['sponsor_platforms']
                )
            except json.JSONDecodeError:
                app.logger.warning(f"Failed to parse sponsor_platforms for booking {booking_id}")
                platforms = []
        elif booking['offer_platform']:
            platforms = [booking['offer_platform']]

        booking['platforms'] = platforms
        booking['net_earnings'] = (
            str(round(float(booking['bid_amount']) - float(booking['platform_fee']), 2))
            if booking['bid_amount'] != 0 and float(booking['bid_amount']) >= float(booking['platform_fee'])
            else "0.00"
        )
        del booking['booking_platforms']
        del booking['sponsor_platforms']

        conn.close()
        app.logger.info(f"Booking {booking_id} fetched successfully for {user_role} (ID: {creator_id or brand_id})")
        return jsonify(booking), 200
    except Exception as e:
        app.logger.error(f"Error fetching booking {booking_id}: {str(e)}")
        if 'conn' in locals() and not conn.closed:
            conn.close()
        return jsonify({"error": str(e)}), 500

# 💰 Create Payment (PayPal)
@app.route('/create-paypal-payment', methods=['POST', 'OPTIONS'])
def create_paypal_payment():
    if request.method == 'OPTIONS':
        response = jsonify({"message": "CORS preflight successful"})
        response.headers['Access-Control-Allow-Origin'] = 'http://localhost:3000'
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        response.headers['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
        return response, 200

    try:
        brand_id = session.get('brand_id')
        app.logger.debug(f"Session data: {sorted(session.keys())}")
        if not brand_id:
            app.logger.error("No brand ID in session")
            return jsonify({"error": "Unauthorized: No brand ID in session"}), 403

        data = request.json
        app.logger.debug(f"Received payload for PayPal payment: {data}")
        amount = data.get("amount")  # In cents
        booking_id = data.get("booking_id")
        creator_id = data.get("creator_id")
        booking_type = data.get("booking_type")
        return_url = data.get("return_url")
        cancel_url = data.get("cancel_url")
        payment_method = data.get("payment_method")

        # Validate required fields
        required_fields = ['amount', 'booking_id', 'creator_id', 'booking_type', 'return_url', 'cancel_url', 'payment_method']
        missing = [k for k in required_fields if data.get(k) is None]
        if missing:
            app.logger.error(f"Missing required parameters: {missing}, received payload: {data}")
            return jsonify({"error": f"Missing required parameters: {', '.join(missing)}"}), 400

        if payment_method != 'paypal':
            app.logger.error(f"Invalid payment method: {payment_method}")
            return jsonify({"error": f"Invalid payment method: expected 'paypal', got '{payment_method}'"}), 400

        if not isinstance(amount, (int, float)) or amount <= 0:
            app.logger.error(f"Invalid amount: {amount}")
            return jsonify({"error": "Amount must be a positive number"}), 400

        if booking_type not in ['Sponsor', 'Campaign Invite']:
            app.logger.error(f"Invalid booking type: {booking_type}")
            return jsonify({"error": f"Invalid booking type: expected 'Sponsor' or 'Campaign Invite', got '{booking_type}'"}), 400

        conn = get_db_connection()
        conn.autocommit = False
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        try:
            # Verify booking exists and is in correct state
            cursor.execute(
                '''
                SELECT id, brand_id, status, content_status, payment_status, price, type, transaction_id, bid_amount
                FROM bookings 
                WHERE id = %s AND brand_id = %s
                ''',
                (booking_id, brand_id)
            )
            booking = cursor.fetchone()
            if not booking:
                conn.rollback()
                app.logger.error(f"Booking {booking_id} not found or not authorized for brand {brand_id}")
                return jsonify({"error": "Booking not found or not authorized"}), 404
            
            # Validate content_status for non-subscription bookings
            if booking['type'] != 'Subscription' and booking['content_status'] != 'Published':
                conn.rollback()
                app.logger.error(f"Cannot initiate payment for booking {booking_id} in content_status {booking['content_status']}")
                return jsonify({"error": f"Payment can only be initiated for Published bookings, current status: {booking['content_status']}"}), 400

            # Log current state for debugging
            app.logger.debug(f"Booking {booking_id} current state: type={booking['type']}, status={booking['status']}, content_status={booking['content_status']}, payment_status={booking['payment_status']}")

            # Check payment status
            if booking['payment_status'] == 'Completed':
                conn.rollback()
                app.logger.error(f"Payment already completed for booking {booking_id}")
                return jsonify({"error": "Payment already completed"}), 400
            
            # Allow On Hold or Pending with transaction verification
            if booking['payment_status'] not in ['On Hold', 'Pending']:
                conn.rollback()
                app.logger.error(f"Payment not in On Hold or Pending state for booking {booking_id}: {booking['payment_status']}")
                return jsonify({"error": f"Payment status must be On Hold or Pending, current: {booking['payment_status']}"}), 400
            
            # Verify transaction status if Pending
            if booking['payment_status'] == 'Pending' and booking['transaction_id']:
                try:
                    payment = paypalrestsdk.Payment.find(booking['transaction_id'])
                    if payment.state == 'approved':
                        conn.rollback()
                        app.logger.error(f"Payment already completed for booking {booking_id}: {booking['transaction_id']}")
                        return jsonify({"error": "Payment already completed"}), 400
                    elif payment.state in ['created', 'pending']:
                        approval_url = next(link.href for link in payment.links if link.rel == "approval_url")
                        app.logger.debug(f"Returning existing approval_url for booking {booking_id}: {approval_url}")
                        conn.commit()
                        cursor.close()
                        conn.close()
                        return jsonify({"payment_id": payment.id, "approval_url": approval_url}), 200
                except paypalrestsdk.exceptions.ResourceNotFound:
                    app.logger.warning(f"Invalid transaction_id for booking {booking_id}: {booking['transaction_id']}, resetting")
                    cursor.execute(
                        '''
                        UPDATE bookings
                        SET transaction_id = NULL,
                            payment_status = 'On Hold',
                            updated_at = NOW()
                        WHERE id = %s AND brand_id = %s
                        ''',
                        (booking_id, brand_id)
                    )
                    conn.commit()
                except Exception as e:
                    conn.rollback()
                    app.logger.error(f"Error verifying PayPal payment for booking {booking_id}: {str(e)}")
                    return jsonify({"error": f"Error verifying payment status: {str(e)}"}), 500

            # Validate amount
            expected_amount = booking['bid_amount'] if booking['bid_amount'] is not None else booking['price']
            if expected_amount is None or int(expected_amount * 100) != amount:
                conn.rollback()
                app.logger.error(f"Amount mismatch: Expected {expected_amount} vs Received {amount/100}")
                return jsonify({"error": f"Amount mismatch: expected {expected_amount}, got {amount/100}"}), 400

            # Calculate commission (15%)
            commission_rate = 0.15
            commission_amount = int(amount * commission_rate)  # In cents
            net_amount = (amount - commission_amount) / 100.0  # In euros
            total_amount = amount / 100.0  # In euros

            # Fetch creator's email from users table via creators.user_id
            cursor.execute(
                '''
                SELECT u.email 
                FROM creators c
                JOIN users u ON c.user_id = u.id
                WHERE c.id = %s
                ''',
                (creator_id,)
            )
            creator = cursor.fetchone()
            if not creator or not creator['email']:
                conn.rollback()
                app.logger.error(f"Creator {creator_id} has no email for PayPal payment")
                return jsonify({"error": "Creator's PayPal account not set up"}), 400

            # Create PayPal payment
            payment = paypalrestsdk.Payment({
                "intent": "sale",
                "payer": {"payment_method": "paypal"},
                "transactions": [{
                    "amount": {
                        "total": f"{total_amount:.2f}",
                        "currency": "EUR",
                        "details": {
                            "subtotal": f"{net_amount:.2f}",
                            "fee": f"{commission_amount / 100.0:.2f}"
                        }
                    },
                    "description": f"Payment for booking {booking_id}",
                    "payee": {"email": creator['email']}
                }],
                "redirect_urls": {
                    "return_url": return_url,
                    "cancel_url": cancel_url
                }
            })

            if payment.create():
                approval_url = next(link.href for link in payment.links if link.rel == "approval_url")
                # Update booking with transaction_id, payment_status, payment_method, and platform_fee
                cursor.execute(
                    '''
                    UPDATE bookings 
                    SET payment_status = 'Pending', 
                        transaction_id = %s, 
                        payment_method = 'paypal', 
                        platform_fee = %s,
                        updated_at = NOW() 
                    WHERE id = %s AND brand_id = %s
                    RETURNING payment_status, transaction_id, payment_method, platform_fee, status, content_status
                    ''',
                    (payment.id, commission_amount / 100.0, booking_id, brand_id)
                )
                updated_booking = cursor.fetchone()
                if not updated_booking:
                    conn.rollback()
                    app.logger.error(f"Failed to update booking {booking_id}")
                    return jsonify({"error": "Failed to update booking"}), 500
                app.logger.info(f"Booking {booking_id} updated: payment_status={updated_booking['payment_status']}, transaction_id={updated_booking['transaction_id']}, payment_method={updated_booking['payment_method']}, platform_fee={updated_booking['platform_fee']}, status={updated_booking['status']}, content_status={updated_booking['content_status']}")
                conn.commit()
                cursor.close()
                conn.close()
                return jsonify({"payment_id": payment.id, "approval_url": approval_url}), 200
            else:
                conn.rollback()
                app.logger.error(f"PayPal payment creation failed: {payment.error}")
                return jsonify({"error": payment.error.get('message', 'PayPal payment creation failed')}), 400

        finally:
            if 'cursor' in locals():
                cursor.close()
            if 'conn' in locals() and not conn.closed:
                conn.close()

    except Exception as e:
        app.logger.error(f"Error creating PayPal payment for booking {booking_id}: {str(e)}")
        if 'conn' in locals() and not conn.closed:
            conn.rollback()
        return jsonify({"error": str(e)}), 500


@app.route('/connect-stripe-account', methods=['POST'])
def connect_stripe_account():
    try:
        creator_id = session.get('creator_id')
        if not creator_id:
            app.logger.error("No creator_id in session")
            return jsonify({"error": "Unauthorized"}), 403

        data = request.json
        email = data.get('email')
        if not email:
            return jsonify({"error": "Email is required"}), 400

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        # Check if creator already has a Stripe account
        cursor.execute('SELECT stripe_account_id FROM creators WHERE id = %s', (creator_id,))
        creator = cursor.fetchone()
        if creator['stripe_account_id']:
            conn.close()
            return jsonify({"message": "Stripe account already connected"}), 200

        # Create Stripe Express account
        account = stripe.Account.create(
            type='express',
            country='FR',  # Adjust based on your region
            email=email,
            capabilities={'card_payments': {'requested': True}, 'transfers': {'requested': True}},
            metadata={'creator_id': creator_id}
        )

        # Store Stripe account ID
        cursor.execute(
            'UPDATE creators SET stripe_account_id = %s WHERE id = %s',
            (account.id, creator_id)
        )
        conn.commit()
        cursor.close()
        conn.close()

        # Create account link for onboarding
        account_link = stripe.AccountLink.create(
            account=account.id,
            refresh_url='https://newcollab.co/stripe/reauth',
            return_url='https://newcollab.co/stripe/success',
            type='account_onboarding'
        )

        app.logger.info(f"Stripe account created for creator {creator_id}: {account.id}")
        return jsonify({"url": account_link.url}), 200

    except stripe.error.StripeError as e:
        app.logger.error(f"Stripe error creating account for creator {creator_id}: {str(e)}")
        return jsonify({"error": f"Stripe error: {str(e)}"}), 400
    except Exception as e:
        app.logger.error(f"Error connecting Stripe account for creator {creator_id}: {str(e)}")
        return jsonify({"error": str(e)}), 500

@app.route('/creator/stripe-account-status', methods=['GET'])
def get_stripe_account_status():
    try:
        creator_id = session.get('creator_id')
        if not creator_id:
            app.logger.error("No creator ID in session")
            return jsonify({"error": "Unauthorized: No creator ID in session"}), 403

        conn = get_db_connection()
        if not conn:
            app.logger.error("Database connection failed")
            return jsonify({"error": "Database connection failed"}), 500

        cursor = conn.cursor(cursor_factory=RealDictCursor)
        cursor.execute('''
            SELECT c.stripe_account_id, u.email 
            FROM creators c
            JOIN users u ON c.user_id = u.id
            WHERE c.id = %s
        ''', (creator_id,))
        creator = cursor.fetchone()
        conn.close()

        if not creator:
            app.logger.error(f"Creator {creator_id} not found")
            return jsonify({"error": "Creator not found"}), 404

        response = {
            "stripe_account_id": creator['stripe_account_id'],
            "email": creator['email'],
            "onboarding_complete": False
        }

        if creator['stripe_account_id']:
            # Check onboarding status
            account = stripe.Account.retrieve(creator['stripe_account_id'])
            response['onboarding_complete'] = account.details_submitted and not account.requirements.currently_due

        app.logger.info(f"Retrieved Stripe account status for creator {creator_id}")
        return jsonify(response), 200
    except stripe.error.StripeError as e:
        app.logger.error(f"Stripe error checking status for creator {creator_id}: {str(e)}")
        return jsonify({"error": f"Stripe error: {str(e)}"}), 400
    except Exception as e:
        app.logger.error(f"Error checking Stripe account status: {str(e)}")
        return jsonify({"error": str(e)}), 500




@app.route('/creator/stripe-dashboard', methods=['GET'])
def get_stripe_dashboard():
    try:
        creator_id = session.get('creator_id')
        if not creator_id:
            app.logger.error("No creator ID in session")
            return jsonify({"error": "Unauthorized: No creator ID in session"}), 403

        conn = get_db_connection()
        if not conn:
            app.logger.error("Database connection failed")
            return jsonify({"error": "Database connection failed"}), 500

        cursor = conn.cursor(cursor_factory=RealDictCursor)
        cursor.execute('SELECT stripe_account_id FROM creators WHERE id = %s', (creator_id,))
        creator = cursor.fetchone()
        conn.close()

        if not creator:
            app.logger.error(f"Creator {creator_id} not found")
            return jsonify({"error": "Creator not found"}), 404

        if not creator['stripe_account_id']:
            app.logger.error(f"No Stripe account connected for creator {creator_id}")
            return jsonify({"error": "No Stripe account connected"}), 400

        # Check onboarding status
        account = stripe.Account.retrieve(creator['stripe_account_id'])
        if not account.details_submitted or account.requirements.currently_due:
            # Generate onboarding link
            account_link = stripe.AccountLink.create(
                account=creator['stripe_account_id'],
                refresh_url='https://newcollab.co/stripe/reauth',  # Adjust for production
                return_url='https://newcollab.co/creator/dashboard/payments',  # Adjust for production
                type='account_onboarding'
            )
            return jsonify({"onboarding_required": True, "onboarding_url": account_link.url}), 200

        # Generate login link if onboarding is complete
        login_link = stripe.Account.create_login_link(
            creator['stripe_account_id'],
            redirect_url='https://newcollab.co/creator/dashboard/payments'  # Adjust for production
        )

        app.logger.info(f"Generated Stripe dashboard link for creator {creator_id}")
        return jsonify({"url": login_link.url}), 200

    except stripe.error.StripeError as e:
        app.logger.error(f"Stripe error generating dashboard link for creator {creator_id}: {str(e)}")
        return jsonify({"error": f"Stripe error: {str(e)}"}), 400
    except Exception as e:
        app.logger.error(f"Error generating Stripe dashboard link for creator {creator_id}: {str(e)}")
        return jsonify({"error": str(e)}), 500

@app.route('/stripe/confirm', methods=['POST', 'OPTIONS'])
def confirm_stripe_account():
    if request.method == 'OPTIONS':
        response = jsonify({'success': True})
        response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', 'https://www.newcollab.co')
        response.headers['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        return response, 200

    _maybe_restore_user_session_from_redis()

    creator_id = session.get('creator_id')
    if not creator_id:
        app.logger.error("No creator_id in session for /stripe/confirm")
        response = jsonify({"error": "Unauthorized: No creator ID in session"})
        response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', 'https://www.newcollab.co')
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        return response, 401

    conn = get_db_connection()
    if not conn:
        app.logger.error("🔥 Database connection failed")
        response = jsonify({'error': 'Database connection failed'})
        response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', 'https://www.newcollab.co')
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        return response, 500

    cursor = conn.cursor(cursor_factory=RealDictCursor)
    try:
        cursor.execute('SELECT stripe_account_id FROM creators WHERE id = %s', (creator_id,))
        creator = cursor.fetchone()
        if not creator or not creator['stripe_account_id']:
            app.logger.error(f"No Stripe account for creator {creator_id}")
            response = jsonify({"error": "No Stripe account found"})
            response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', 'https://www.newcollab.co')
            response.headers['Access-Control-Allow-Credentials'] = 'true'
            return response, 404

        account = stripe.Account.retrieve(creator['stripe_account_id'])
        if account.charges_enabled and account.payouts_enabled and account.details_submitted:
            app.logger.info(f"Stripe account confirmed for creator {creator_id}: {creator['stripe_account_id']}")
            response = jsonify({"message": "Stripe account confirmed", "stripe_connected": True})
            response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', 'https://www.newcollab.co')
            response.headers['Access-Control-Allow-Credentials'] = 'true'
            return response, 200
        else:
            app.logger.warning(f"Stripe account not fully onboarded for creator {creator_id}: {creator['stripe_account_id']}")
            response = jsonify({"error": "Stripe account not fully onboarded", "stripe_connected": False})
            response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', 'https://www.newcollab.co')
            response.headers['Access-Control-Allow-Credentials'] = 'true'
            return response, 400

    except stripe.error.StripeError as e:
        app.logger.error(f"Stripe error: {str(e)}")
        response = jsonify({"error": f"Stripe error: {str(e)}"})
        response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', 'https://www.newcollab.co')
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        return response, 400
    except Exception as e:
        app.logger.error(f"Error in /stripe/confirm for creator {creator_id}: {str(e)}")
        response = jsonify({"error": "An unexpected error occurred. Please try again later."})
        response.headers['Access-Control-Allow-Origin'] = request.headers.get('Origin', 'https://www.newcollab.co')
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        return response, 500
    finally:
        cursor.close()
        conn.close()


@app.route('/sitemap.xml', methods=['GET'])
def sitemap():
    """
    Generate dynamic sitemap for all PR brand pages.
    Note: canonical SEO sitemap lives at https://newcollab.co/sitemap.xml (Next.js).
    This API route is a fallback for crawlers that hit api.newcollab.co.
    """
    from datetime import datetime as dt

    def _lastmod(value=None):
        if value is None:
            return dt.utcnow().strftime('%Y-%m-%d')
        if hasattr(value, 'strftime'):
            return value.strftime('%Y-%m-%d')
        text = str(value).strip()
        return text[:10] if len(text) >= 10 else dt.utcnow().strftime('%Y-%m-%d')

    try:
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        # Fetch all PR brands with slugs
        cursor.execute('''
            SELECT slug, updated_at
            FROM pr_brands
            WHERE slug IS NOT NULL
              AND TRIM(slug) <> ''
            ORDER BY updated_at DESC NULLS LAST
        ''')
        pr_brands = cursor.fetchall() or []

        cursor.close()
        conn.close()

        today = _lastmod()
        # Build sitemap XML
        sitemap_xml = '''<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
'''

        # Add homepage
        sitemap_xml += f'''  <url>
    <loc>https://newcollab.co/</loc>
    <lastmod>{today}</lastmod>
    <changefreq>daily</changefreq>
    <priority>1.0</priority>
  </url>
'''

        # Add main directory page
        sitemap_xml += f'''  <url>
    <loc>https://newcollab.co/directory</loc>
    <lastmod>{today}</lastmod>
    <changefreq>daily</changefreq>
    <priority>0.9</priority>
  </url>
'''

        # Add category directory pages
        categories = ['skincare', 'k-beauty', 'australia']
        for category in categories:
            sitemap_xml += f'''  <url>
    <loc>https://newcollab.co/directory/{category}</loc>
    <lastmod>{today}</lastmod>
    <changefreq>daily</changefreq>
    <priority>0.85</priority>
  </url>
'''

        # Add all PR brand pages
        for brand in pr_brands:
            slug = (brand.get('slug') or '').strip()
            if not slug:
                continue
            last_mod = _lastmod(brand.get('updated_at'))
            sitemap_xml += f'''  <url>
    <loc>https://newcollab.co/brand/{slug}</loc>
    <lastmod>{last_mod}</lastmod>
    <changefreq>weekly</changefreq>
    <priority>0.8</priority>
  </url>
'''

        sitemap_xml += '</urlset>'

        # Return XML response with correct content type
        response = app.make_response(sitemap_xml)
        response.headers['Content-Type'] = 'application/xml'
        return response

    except Exception as e:
        app.logger.error(f"Error generating sitemap: {str(e)}")
        import traceback
        app.logger.error(traceback.format_exc())
        return "Error generating sitemap", 500


# Enable CORS for all routes
app.secret_key = os.urandom(24)

if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    app.run(host='0.0.0.0', port=port)