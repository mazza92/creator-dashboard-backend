"""
Subscription Routes for Creator PR CRM
Handles Stripe subscription checkout and management
"""

from flask import Blueprint, request, jsonify, session
from flask_jwt_extended import get_jwt_identity
import stripe
import os
import re
import requests
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from datetime import datetime
from psycopg2.extras import RealDictCursor
import json

# GA4 Measurement Protocol configuration
GA4_MEASUREMENT_ID = os.getenv('GA4_MEASUREMENT_ID', 'G-XXXXXXXXXX')  # e.g., G-ABC123XYZ
GA4_API_SECRET = os.getenv('GA4_API_SECRET')  # From GA4 Admin > Data Streams > Measurement Protocol API secrets


def send_ga4_event(client_id, event_name, params=None):
    """
    Send server-side event to GA4 using Measurement Protocol.
    Used for tracking revenue events that happen on the backend (e.g., Stripe webhooks).
    """
    if not GA4_API_SECRET:
        print(f"⚠️  GA4_API_SECRET not set, skipping {event_name} event")
        return False

    url = f"https://www.google-analytics.com/mp/collect?measurement_id={GA4_MEASUREMENT_ID}&api_secret={GA4_API_SECRET}"

    payload = {
        "client_id": client_id,
        "events": [{
            "name": event_name,
            "params": params or {}
        }]
    }

    try:
        response = requests.post(url, json=payload, timeout=5)
        if response.status_code == 204:
            print(f"✅ GA4 event sent: {event_name}")
            return True
        else:
            print(f"⚠️  GA4 event failed ({response.status_code}): {event_name}")
            return False
    except Exception as e:
        print(f"❌ Error sending GA4 event: {e}")
        return False


def send_pro_subscriber_notification(creator_data, tier, amount, interval):
    """
    Send internal email notification to team@newcollab.co when a new Pro subscriber signs up.
    """
    try:
        smtp_server = os.getenv('SMTP_SERVER', 'smtp.gmail.com')
        smtp_port = int(os.getenv('SMTP_PORT', 587))
        smtp_username = os.getenv('SMTP_USERNAME')
        smtp_password = os.getenv('SMTP_PASSWORD')

        if not smtp_username or not smtp_password:
            print("⚠️  SMTP credentials not set, skipping Pro subscriber notification")
            return False

        to_email = 'team@newcollab.co'

        # Format amount (convert from cents)
        amount_formatted = f"${amount / 100:.2f}" if amount else "N/A"

        # Build email content
        subject = f"🎉 New Pro Subscriber: @{creator_data.get('username', 'Unknown')}"

        html_content = f"""
        <html>
        <body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; padding: 20px; max-width: 600px;">
            <h2 style="color: #10b981; margin-bottom: 20px;">🎉 New Pro Subscriber!</h2>

            <div style="background: #f9fafb; border-radius: 12px; padding: 20px; margin-bottom: 20px;">
                <table style="width: 100%; border-collapse: collapse;">
                    <tr>
                        <td style="padding: 8px 0; color: #6b7280; width: 120px;">Creator:</td>
                        <td style="padding: 8px 0; font-weight: 600;">@{creator_data.get('username', 'N/A')}</td>
                    </tr>
                    <tr>
                        <td style="padding: 8px 0; color: #6b7280;">Email:</td>
                        <td style="padding: 8px 0;">{creator_data.get('email', 'N/A')}</td>
                    </tr>
                    <tr>
                        <td style="padding: 8px 0; color: #6b7280;">Tier:</td>
                        <td style="padding: 8px 0; font-weight: 600; color: #7c3aed;">{tier.upper()}</td>
                    </tr>
                    <tr>
                        <td style="padding: 8px 0; color: #6b7280;">Billing:</td>
                        <td style="padding: 8px 0;">{interval.capitalize()}</td>
                    </tr>
                    <tr>
                        <td style="padding: 8px 0; color: #6b7280;">Amount:</td>
                        <td style="padding: 8px 0; font-weight: 600; color: #10b981;">{amount_formatted}</td>
                    </tr>
                    <tr>
                        <td style="padding: 8px 0; color: #6b7280;">Followers:</td>
                        <td style="padding: 8px 0;">{creator_data.get('followers', 'N/A'):,}</td>
                    </tr>
                    <tr>
                        <td style="padding: 8px 0; color: #6b7280;">Creator ID:</td>
                        <td style="padding: 8px 0;">#{creator_data.get('id', 'N/A')}</td>
                    </tr>
                </table>
            </div>

            <p style="color: #6b7280; font-size: 13px;">
                Converted at {datetime.now().strftime('%Y-%m-%d %H:%M UTC')}
            </p>
        </body>
        </html>
        """

        text_content = f"""
New Pro Subscriber!

Creator: @{creator_data.get('username', 'N/A')}
Email: {creator_data.get('email', 'N/A')}
Tier: {tier.upper()}
Billing: {interval.capitalize()}
Amount: {amount_formatted}
Followers: {creator_data.get('followers', 'N/A')}
Creator ID: #{creator_data.get('id', 'N/A')}

Converted at {datetime.now().strftime('%Y-%m-%d %H:%M UTC')}
        """

        msg = MIMEMultipart('alternative')
        msg['From'] = f"Newcollab <{smtp_username}>"
        msg['To'] = to_email
        msg['Subject'] = subject
        msg.attach(MIMEText(text_content, 'plain'))
        msg.attach(MIMEText(html_content, 'html'))

        server = smtplib.SMTP(smtp_server, smtp_port)
        server.starttls()
        server.login(smtp_username, smtp_password)
        server.sendmail(smtp_username, to_email, msg.as_string())
        server.quit()

        print(f"✅ Pro subscriber notification sent for @{creator_data.get('username')}")
        return True

    except Exception as e:
        print(f"❌ Error sending Pro subscriber notification: {e}")
        return False


def _send_creator_resend(to_email, subject, html):
    if not to_email:
        return False
    try:
        from services.resend_mail import send_resend_email
        result = send_resend_email(to_email, subject, html)
        ok = bool(result.get('success'))
        if not ok:
            print(f"[retention] Resend failed: {result.get('error')}")
        return ok
    except Exception as exc:
        print(f"[retention] email failed: {exc}")
        return False


def _creator_by_stripe(cursor, subscription_id=None, customer_id=None):
    if subscription_id:
        cursor.execute(
            '''
            SELECT c.id, c.username, u.email, c.stripe_customer_id, c.stripe_subscription_id
            FROM creators c
            JOIN users u ON u.id = c.user_id
            WHERE c.stripe_subscription_id = %s
            ''',
            (subscription_id,),
        )
        row = cursor.fetchone()
        if row:
            return row
    if customer_id:
        cursor.execute(
            '''
            SELECT c.id, c.username, u.email, c.stripe_customer_id, c.stripe_subscription_id
            FROM creators c
            JOIN users u ON u.id = c.user_id
            WHERE c.stripe_customer_id = %s
            ORDER BY c.id DESC
            LIMIT 1
            ''',
            (customer_id,),
        )
        return cursor.fetchone()
    return None


subscription_bp = Blueprint('subscription', __name__, url_prefix='/api/subscription')

# Stripe configuration
stripe.api_key = os.getenv('STRIPE_SECRET_KEY')

def get_db_connection():
    """Get database connection"""
    import psycopg2
    return psycopg2.connect(
        host=os.getenv('DB_HOST'),
        port=os.getenv('DB_PORT', 5432),
        database=os.getenv('DB_NAME'),
        user=os.getenv('DB_USER'),
        password=os.getenv('DB_PASSWORD')
    )

def get_creator_id_from_session():
    """Get creator ID from session or JWT"""
    # Try session first
    creator_id = session.get('creator_id')
    if creator_id:
        return creator_id

    # Try JWT if session doesn't have it
    try:
        user_id = get_jwt_identity()
        if user_id:
            # Fetch creator_id from user_id
            conn = get_db_connection()
            cursor = conn.cursor(cursor_factory=RealDictCursor)
            cursor.execute('SELECT id FROM creators WHERE user_id = %s', (user_id,))
            creator = cursor.fetchone()
            cursor.close()
            conn.close()
            if creator:
                return creator['id']
    except:
        pass

    return None

def check_subscription_limits(creator_id, action_type):
    """
    Check if creator can perform action based on subscription tier
    action_type: 'save_brand' or 'send_pitch'
    Returns: (allowed: bool, message: str, current_count: int, limit: int)
    """
    conn = get_db_connection()
    cursor = conn.cursor(cursor_factory=RealDictCursor)

    cursor.execute('''
        SELECT subscription_tier, brands_saved_count, pitches_sent_this_week
        FROM creators
        WHERE id = %s
    ''', (creator_id,))
    creator = cursor.fetchone()
    cursor.close()
    conn.close()

    if not creator:
        return False, "Creator not found", 0, 0

    tier = creator['subscription_tier'] or 'free'

    # Free users get 3 unlocks/contacts per MONTH (not week)
    FREE_MONTHLY_LIMIT = 3
    # Pro: unlimited

    if tier == 'free':
        # UNLIMITED: Save/browse brands - let free users explore everything
        if action_type == 'save_brand':
            return True, "", 0, -1  # Unlimited saves for free tier

        # DEPRECATED: New system uses unlocks_remaining in creators table
        if action_type == 'send_pitch':
            count = creator['pitches_sent_this_week'] or 0
            if count >= FREE_MONTHLY_LIMIT:
                return False, f"You've used all your free applications this month. Go Pro and Polly runs your week: pitches from your Gmail, follow-ups, and the reply that turns a yes into paid. Applications are unlimited.", count, FREE_MONTHLY_LIMIT
            return True, "", count, FREE_MONTHLY_LIMIT

    # Pro: unlimited everything
    return True, "", 0, -1  # -1 means unlimited

@subscription_bp.route('/check-limits', methods=['POST'])
def check_limits():
    """Check if user can perform action"""
    try:
        creator_id = get_creator_id_from_session()
        if not creator_id:
            return jsonify({'error': 'Not authenticated'}), 401

        action_type = request.json.get('action_type')  # 'save_brand' or 'send_pitch'

        allowed, message, current, limit = check_subscription_limits(creator_id, action_type)

        return jsonify({
            'allowed': allowed,
            'message': message,
            'current_count': current,
            'limit': limit,
            'upgrade_required': not allowed
        })
    except Exception as e:
        print(f"Error checking limits: {e}")
        return jsonify({'error': str(e)}), 500

def _log_checkout_source(conn, creator_id, metadata, session_id=None):
    """Which screen sold Pro (polly, directory, ...). Webhook and confirm both call this."""
    try:
        meta = dict(metadata or {})
        cid = int(creator_id)
    except (TypeError, ValueError):
        return
    try:
        from services.polly_usage import log_usage
        cur = conn.cursor()
        cur.execute(
            """
            SELECT 1 FROM polly_usage_events
            WHERE creator_id = %s AND event = 'checkout_completed' AND meta->>'session_id' = %s
            """,
            (cid, str(session_id or '')),
        )
        if cur.fetchone():
            return
        log_usage(conn, cid, 'checkout_completed', intent=meta.get('source') or 'unknown', meta={
            'source': meta.get('source') or 'unknown',
            'email_campaign': meta.get('email_campaign'),
            'interval': meta.get('interval'),
            'session_id': str(session_id or ''),
        })
    except Exception as err:
        print(f"[subscription] checkout source log skipped: {err}")
        try:
            conn.rollback()
        except Exception:
            pass


@subscription_bp.route('/trial-offer', methods=['GET'])
def trial_offer():
    """Same check as create-checkout, so the paywall only promises a trial checkout will honour."""
    from services.quota_trial_test import TRIAL_DAYS, checkout_trial_eligible

    creator_id = get_creator_id_from_session()
    if not creator_id:
        return jsonify({'trial_days': 0, 'invited': False})
    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        eligible = checkout_trial_eligible(cursor, creator_id)
        invited = False
        if eligible:
            # Came in through the free-week link (or the cold email that carries it): Polly leads with the offer.
            from services.creator_offers import has_trial_offer
            from services.quota_trial_test import outreach_trial_eligible
            invited = bool(has_trial_offer(cursor, creator_id) or outreach_trial_eligible(cursor, creator_id))
        cursor.close()
        return jsonify({'trial_days': TRIAL_DAYS if eligible else 0, 'invited': invited})
    except Exception as e:
        print(f"⚠️ trial offer check failed for creator {creator_id}: {e}")
        return jsonify({'trial_days': 0})
    finally:
        if conn:
            conn.close()


@subscription_bp.route('/start-choice', methods=['GET', 'POST'])
def start_choice():
    """Newly approved creators in the test choose a 7-day Autopilot trial or 3 free pitches
    (services/start_choice.py). GET: whether to show the screen. POST {choice: 'trial'|'free'}: record it."""
    from services import start_choice as sc
    from services.quota_trial_test import TRIAL_DAYS

    creator_id = get_creator_id_from_session()
    if not creator_id:
        return jsonify({'show': False}), 401 if request.method == 'POST' else 200
    conn = None
    try:
        conn = get_db_connection()
        if request.method == 'POST':
            choice = str((request.get_json(silent=True) or {}).get('choice') or '').strip().lower()
            return jsonify({'ok': sc.record_choice(conn, creator_id, choice)})
        out = sc.status(conn, creator_id)
        first_name = ''
        if out['show']:
            cur = conn.cursor()
            cur.execute("SELECT u.first_name FROM creators c JOIN users u ON u.id = c.user_id WHERE c.id = %s",
                        (creator_id,))
            row = cur.fetchone()
            first_name = str((row[0] if row else '') or '').strip().split(' ')[0][:40]
        return jsonify({'show': bool(out['show']), 'trial_days': TRIAL_DAYS if out['show'] else 0,
                        'first_name': first_name})
    except Exception as e:
        print(f"⚠️ start choice failed for creator {creator_id}: {e}")
        return jsonify({'show': False, 'ok': False})
    finally:
        if conn:
            conn.close()


@subscription_bp.route('/create-checkout', methods=['POST'])
def create_checkout_session():
    """Create Stripe Checkout session for subscription"""
    try:
        creator_id = get_creator_id_from_session()
        if not creator_id:
            return jsonify({'error': 'Not authenticated'}), 401

        body = request.json or {}
        tier = body.get('tier')  # 'pro'
        interval = body.get('interval', 'monthly')  # 'monthly' or 'yearly'
        offer = (body.get('offer') or '').strip().lower()

        if tier != 'pro':
            return jsonify({'error': 'Invalid tier'}), 400

        if interval not in ['monthly', 'yearly']:
            return jsonify({'error': 'Invalid interval'}), 400

        # Get creator email from users table
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        cursor.execute('''
            SELECT u.email, c.username as name,
                   c.subscription_tier, c.subscription_status,
                   c.stripe_subscription_id, c.stripe_customer_id
            FROM creators c
            JOIN users u ON c.user_id = u.id
            WHERE c.id = %s
        ''', (creator_id,))
        creator = cursor.fetchone()
        if creator:
            try:
                from services.retention_context import open_pause
                if open_pause(conn, creator_id):
                    cursor.close()
                    conn.close()
                    return jsonify({'error': 'Pro is paused. Resume it in Settings instead of starting a new plan.',
                                    'paused': True}), 409
            except Exception as e:
                print(f"⚠️ pause check failed for creator {creator_id}: {e}")
                conn.rollback()
        offer_trial = False
        if creator and offer != 'winback':
            try:
                from services.quota_trial_test import checkout_trial_eligible
                offer_trial = checkout_trial_eligible(cursor, creator_id)
            except Exception as e:
                print(f"⚠️ quota trial check failed for creator {creator_id}: {e}")
        cursor.close()
        conn.close()

        if not creator:
            return jsonify({'error': 'Creator not found'}), 404

        from services.subscription_retention import (
            get_or_create_retention_coupon,
            qualifies_for_winback_coupon,
            stripe_checkout_customer_kwargs,
            stripe_checkout_promo_kwargs,
        )

        apply_winback = (
            offer == 'winback'
            and tier == 'pro'
            and qualifies_for_winback_coupon(creator)
        )
        if apply_winback:
            interval = 'monthly'

        # Get price ID from environment based on interval
        if interval == 'yearly':
            price_id = os.getenv('STRIPE_PRICE_ID_PRO_ANNUAL')
            if not price_id:
                # Fallback to monthly if annual not configured
                price_id = os.getenv('STRIPE_PRICE_ID_PRO')
                interval = 'monthly'
        else:
            price_id = os.getenv('STRIPE_PRICE_ID_PRO')

        if not price_id:
            return jsonify({'error': 'Price ID not configured. Please set STRIPE_PRICE_ID_PRO in environment variables.'}), 500

        # Create Stripe Checkout Session
        frontend_url = os.getenv('FRONTEND_URL', 'http://localhost:3000').rstrip('/')
        coupon_id = get_or_create_retention_coupon(stripe) if apply_winback else None
        metadata = {
            'creator_id': str(creator_id),
            'tier': tier,
            'interval': interval,
            'creator_name': creator.get('name', ''),
        }
        if apply_winback:
            metadata['offer'] = 'winback'
        source = re.sub(r'[^a-z0-9_]', '', str(body.get('source') or '').lower())[:40]
        if source:
            metadata['source'] = source
        email_campaign = re.sub(r'[^a-z0-9_]', '', str(body.get('email_campaign') or '').lower())[:40]
        if email_campaign:
            metadata['email_campaign'] = email_campaign

        from services.checkout_recovery import checkout_recovery_kwargs
        from services.quota_trial_test import TRIAL_DAYS

        trial_kwargs = {}
        if offer_trial and not apply_winback:
            metadata['trial'] = str(TRIAL_DAYS)
            trial_kwargs = {'subscription_data': {'trial_period_days': TRIAL_DAYS}}

        promo_kwargs = stripe_checkout_promo_kwargs(offer if apply_winback else None, creator, coupon_id)
        from services.checkout_page import checkout_submit_text, embedded_ready, publishable_key, trial_end_date

        # On-site checkout (Nov 2026): the same session, mounted in our own page instead of a redirect to stripe.com.
        # Only when the frontend asks and a publishable key is configured; otherwise the hosted page as before.
        embedded = bool(body.get('embedded')) and embedded_ready()
        success = f"{frontend_url}/creator/dashboard/subscription/success?session_id={{CHECKOUT_SESSION_ID}}"
        if embedded:
            metadata['ui'] = 'embedded'
            mode_kwargs = {
                'ui_mode': 'embedded',
                'return_url': success,
                'expires_at': checkout_recovery_kwargs()['expires_at'],
            }
        else:
            mode_kwargs = {
                **checkout_recovery_kwargs(promo_codes='discounts' not in promo_kwargs),
                'success_url': success,
                'cancel_url': f"{frontend_url}/creator/dashboard/subscription/cancel",
            }
        trial_days = TRIAL_DAYS if trial_kwargs else 0
        checkout_session = stripe.checkout.Session.create(
            line_items=[{
                'price': price_id,
                'quantity': 1,
            }],
            mode='subscription',
            metadata=metadata,
            custom_text={'submit': {'message': checkout_submit_text(trial_days)}},
            **mode_kwargs,
            **stripe_checkout_customer_kwargs(offer if apply_winback else None, creator),
            **promo_kwargs,
            **trial_kwargs,
        )

        print(f"✅ Created checkout session for creator {creator_id} - {tier} tier"
              f"{' (embedded)' if embedded else ''}")

        out = {
            'checkout_url': checkout_session.url,
            'session_id': checkout_session.id,
            'trial_days': trial_days,
        }
        if embedded:
            out.update({
                'client_secret': checkout_session.client_secret,
                'publishable_key': publishable_key(),
                'trial_ends_on': trial_end_date(trial_days),
            })
        return jsonify(out)

    except stripe.error.InvalidRequestError as e:
        print(f"❌ Stripe InvalidRequestError: {e}")
        # Check for specific Stripe account issues
        error_message = str(e)
        if 'cannot currently make live charges' in error_message.lower():
            return jsonify({
                'error': 'Payment processing is temporarily unavailable. Our payment system is being set up. Please try again later or contact support.',
                'code': 'stripe_account_pending'
            }), 503
        return jsonify({'error': error_message}), 400
    except Exception as e:
        print(f"❌ Error creating checkout session: {e}")
        import traceback
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@subscription_bp.route('/portal', methods=['POST'])
def create_portal_session():
    """Create Stripe Customer Portal session for managing subscription"""
    try:
        creator_id = get_creator_id_from_session()
        if not creator_id:
            return jsonify({'error': 'Not authenticated'}), 401

        # Get creator's Stripe customer ID
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        cursor.execute('SELECT stripe_customer_id FROM creators WHERE id = %s', (creator_id,))
        creator = cursor.fetchone()
        cursor.close()
        conn.close()

        if not creator or not creator.get('stripe_customer_id'):
            return jsonify({'error': 'No active subscription found'}), 404

        frontend_url = os.getenv('FRONTEND_URL', 'http://localhost:3000').rstrip('/')

        from services.subscription_retention import get_retention_portal_configuration_id

        portal_kwargs = {
            'customer': creator['stripe_customer_id'],
            'return_url': f"{frontend_url}/creator/dashboard/settings",
        }
        portal_config_id = get_retention_portal_configuration_id(stripe)
        if portal_config_id:
            portal_kwargs['configuration'] = portal_config_id

        portal_session = stripe.billing_portal.Session.create(**portal_kwargs)

        return jsonify({'portal_url': portal_session.url})

    except stripe.error.InvalidRequestError as e:
        error_message = str(e)
        print(f"❌ Stripe InvalidRequestError in portal: {e}")

        # Handle test mode customer ID used with live mode keys
        if 'No such customer' in error_message:
            # Clear invalid customer data and reset to free tier
            try:
                conn = get_db_connection()
                cursor = conn.cursor()
                cursor.execute('''
                    UPDATE creators
                    SET stripe_customer_id = NULL,
                        stripe_subscription_id = NULL,
                        subscription_tier = 'free',
                        unlocks_tier = 'free',
                        subscription_status = 'inactive'
                    WHERE id = %s
                ''', (creator_id,))
                conn.commit()
                cursor.close()
                conn.close()
                print(f"✅ Cleared invalid test-mode Stripe data for creator {creator_id}")
            except Exception as db_error:
                print(f"❌ Error clearing Stripe data: {db_error}")

            return jsonify({
                'error': 'Your subscription data was from a test environment and has been reset. Please subscribe again to access premium features.',
                'code': 'customer_not_found'
            }), 400

        return jsonify({'error': error_message}), 400
    except Exception as e:
        print(f"❌ Error creating portal session: {e}")
        return jsonify({'error': str(e)}), 500

@subscription_bp.route('/confirm-checkout', methods=['POST'])
def confirm_checkout():
    """Confirm and activate subscription from checkout session"""
    try:
        creator_id = get_creator_id_from_session()
        if not creator_id:
            return jsonify({'error': 'Not authenticated'}), 401

        session_id = request.json.get('session_id')
        if not session_id:
            return jsonify({'error': 'Missing session_id'}), 400

        # Retrieve the checkout session from Stripe
        checkout_session = stripe.checkout.Session.retrieve(session_id)

        payment_ok = checkout_session.payment_status in ('paid', 'no_payment_required')
        session_complete = checkout_session.status == 'complete'
        if not (payment_ok or (session_complete and checkout_session.subscription)):
            return jsonify({'error': 'Payment not completed'}), 400

        # Extract metadata
        tier = checkout_session.metadata.get('tier')
        if tier != 'pro':
            return jsonify({'error': 'Not a subscription checkout'}), 400
        interval = checkout_session.metadata.get('interval', 'monthly')
        subscription_id = checkout_session.subscription
        customer_id = checkout_session.customer

        print(f"✅ Confirming checkout for creator {creator_id} - {tier} tier ({interval})")

        # Update database
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        # Get user email for Meta CAPI
        cursor.execute('''
            SELECT u.email FROM creators c
            JOIN users u ON c.user_id = u.id
            WHERE c.id = %s
        ''', (creator_id,))
        user_row = cursor.fetchone()
        user_email = user_row['email'] if user_row else None

        is_trial = (checkout_session.metadata or {}).get('trial') == '7'
        sub_status = 'trialing' if is_trial else 'active'

        if is_trial:
            # $1 hold, released at once: an empty or blocked card ends the trial here instead of failing on day 7.
            from services.card_check import DECLINED_MESSAGE, verify_trial_card
            check = verify_trial_card(stripe, subscription_id, creator_id)
            if not check.get('ok'):
                cursor.close()
                conn.close()
                return jsonify({'success': False, 'card_declined': True, 'message': DECLINED_MESSAGE,
                                'reason': check.get('reason')}), 402

        cursor.execute('''
            UPDATE creators
            SET subscription_tier = %s,
                subscription_status = %s,
                stripe_subscription_id = %s,
                stripe_customer_id = %s,
                subscription_started_at = NOW()
            WHERE id = %s
        ''', (tier, sub_status, subscription_id, customer_id, creator_id))
        conn.commit()
        cursor.close()
        _log_checkout_source(conn, creator_id, checkout_session.metadata, session_id)
        conn.close()

        print(f"✅ Activated {tier} subscription for creator {creator_id}")

        # Send Meta Conversions API Purchase event (server-side)
        try:
            from services.meta_capi import send_purchase_event
            value = 152 if interval == 'yearly' else 19
            content_id = f"subscription_{tier}_{interval}"
            content_name = f"NewCollab {tier.title()}" + (" Annual" if interval == 'yearly' else "")

            send_purchase_event(
                email=user_email,
                value=value,
                content_name=content_name,
                content_id=content_id,
                event_id=session_id,  # Dedup with browser pixel
                client_ip=request.remote_addr,
                client_user_agent=request.headers.get('User-Agent'),
            )
        except Exception as capi_err:
            print(f"[META CAPI] Failed to send purchase event: {capi_err}")

        # Send TikTok Events API CompletePayment (server-side).
        # Only with marketing consent, mirroring the browser pixel. Same event_id
        # as the pixel on the success page, so TikTok counts the sale once.
        try:
            body = request.json or {}
            if body.get('marketing_consent'):
                from services.tiktok_events import send_event as send_tiktok_event
                forwarded = (request.headers.get('X-Forwarded-For') or '').split(',')[0].strip()
                send_tiktok_event(
                    event='CompletePayment',
                    event_id=session_id,
                    email=user_email,
                    external_id=str(creator_id),
                    value=152 if interval == 'yearly' else 19,
                    currency='USD',
                    content_id=f"subscription_{tier}_{interval}",
                    content_name=f"NewCollab {tier.title()}" + (" Annual" if interval == 'yearly' else ""),
                    ttclid=body.get('ttclid'),
                    ttp=body.get('ttp'),
                    client_ip=forwarded or request.remote_addr,
                    client_user_agent=request.headers.get('User-Agent'),
                    page_url=body.get('page_url'),
                )
        except Exception as tt_err:
            print(f"[TIKTOK EVENTS] Failed to send purchase event: {tt_err}")

        return jsonify({
            'success': True,
            'tier': tier,
            'status': 'active'
        })

    except Exception as e:
        print(f"❌ Error confirming checkout: {e}")
        import traceback
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500

def _cancel_flag(conn, creator_id, creator):
    """Stripe's cancel flag for a paid creator. Read once from Stripe when we haven't mirrored it yet (older rows),
    then kept current by the cancel flow and the subscription.updated webhook."""
    if not creator or (creator.get('subscription_tier') or 'free') == 'free' or not creator.get('stripe_subscription_id'):
        return False
    try:
        from services.billing_access import ensure_columns as ensure_billing_columns, set_cancel_flag, \
            stripe_cancel_scheduled
        ensure_billing_columns(conn)
        cur = conn.cursor()
        cur.execute("SELECT cancel_at_period_end FROM creators WHERE id = %s", (creator_id,))
        row = cur.fetchone()
        flag = (row.get('cancel_at_period_end') if isinstance(row, dict) else row[0]) if row else None
        if flag is None:
            flag = stripe_cancel_scheduled(stripe.Subscription.retrieve(creator['stripe_subscription_id']))
            set_cancel_flag(conn, flag, creator_id=creator_id)
        return bool(flag)
    except Exception as err:
        print(f"[billing] cancel flag lookup failed for creator {creator_id}: {err}")
        conn.rollback()
        return False  # unsure: keep the Cancel link visible rather than claim a cancellation


@subscription_bp.route('/status', methods=['GET'])
def get_subscription_status():
    """Get current subscription status for logged-in creator"""
    try:
        creator_id = get_creator_id_from_session()
        if not creator_id:
            return jsonify({'error': 'Not authenticated'}), 401

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        cursor.execute('''
            SELECT
                subscription_tier,
                subscription_status,
                subscription_started_at,
                subscription_ends_at,
                brands_saved_count,
                pitches_sent_this_week,
                last_pitch_reset,
                daily_unlocks_used,
                last_unlock_date,
                stripe_subscription_id
            FROM creators
            WHERE id = %s
        ''', (creator_id,))
        creator = cursor.fetchone()
        cancel_flag = _cancel_flag(conn, creator_id, creator)

        from datetime import date
        today = date.today()
        month_start = today.replace(day=1)

        # Check if pitch counter needs reset (new month)
        pitches_used = creator.get('pitches_sent_this_week', 0) if creator else 0
        last_pitch_reset = creator.get('last_pitch_reset') if creator else None
        if creator and (last_pitch_reset is None or last_pitch_reset < month_start):
            pitches_used = 0

        # Check if unlock counter needs reset (new month)
        last_unlock = creator.get('last_unlock_date') if creator else None
        monthly_unlocks = creator.get('daily_unlocks_used', 0) if creator else 0
        if creator and (last_unlock is None or last_unlock < month_start):
            monthly_unlocks = 0

        paused = None
        if creator:
            try:
                from services.retention_context import open_pause
                pause = open_pause(conn, creator_id)
                if pause:
                    paused = {'state': pause['state'], 'starts_at': pause['starts_at'].isoformat(),
                              'resumes_at': pause['resumes_at'].isoformat()}
            except Exception as err:
                print(f"[retention] pause lookup skipped: {err}")
                conn.rollback()
        billing = None
        if creator:
            try:
                from services.billing_access import access_state
                billing = access_state(conn, creator_id)
                if billing.get('payment_issue'):
                    billing['pay_url'] = _open_invoice_url(cursor, creator_id)
            except Exception as err:
                print(f"[billing] access state skipped: {err}")
                conn.rollback()
        cursor.close()
        conn.close()

        if not creator:
            return jsonify({'error': 'Creator not found'}), 404

        ends_at = creator.get('subscription_ends_at')
        status_value = creator.get('subscription_status', 'inactive')
        # subscription_ends_at is just the current period end (every Stripe sync writes it), not a cancellation:
        # only Stripe's own cancel flag (mirrored in creators.cancel_at_period_end) says the plan will end.
        cancel_scheduled = bool(
            cancel_flag
            and status_value in ('active', 'trialing', 'past_due')
            and (creator.get('subscription_tier') or 'free') != 'free'
        )

        return jsonify({
            'tier': creator.get('subscription_tier', 'free'),
            'status': status_value,
            'started_at': creator.get('subscription_started_at').isoformat() if creator.get('subscription_started_at') else None,
            'ends_at': ends_at.isoformat() if ends_at else None,
            'cancel_scheduled': cancel_scheduled,
            'pause': paused,
            'billing': billing,
            'brands_saved_count': creator.get('brands_saved_count', 0),
            'pitches_sent_this_week': pitches_used,  # Monthly reset, keeping field name for compatibility
            'daily_unlocks_used': monthly_unlocks  # Monthly reset, keeping field name for compatibility
        })

    except Exception as e:
        print(f"❌ Error getting subscription status: {e}")
        return jsonify({'error': str(e)}), 500


def _open_invoice_url(cursor, creator_id):
    """Stripe's hosted page for the unpaid invoice: one click to pay with a new card."""
    cursor.execute('SELECT stripe_subscription_id FROM creators WHERE id = %s', (creator_id,))
    row = cursor.fetchone() or {}
    sub_id = row.get('stripe_subscription_id')
    if not sub_id:
        return None
    try:
        invoices = stripe.Invoice.list(subscription=sub_id, status='open', limit=1)
        data = invoices.get('data') or []
        return data[0].get('hosted_invoice_url') if data else None
    except Exception as err:
        print(f"[billing] open invoice lookup failed: {err}")
        return None


@subscription_bp.route('/cron/billing-access', methods=['GET', 'POST'])
def cron_billing_access():
    """Hourly: Pro access matches Stripe (past due beyond grace, failed trials, missed webhooks)."""
    from routes.polly import _cron_authorized
    if not _cron_authorized():
        return jsonify({'success': False, 'error': 'unauthorized'}), 401
    from services.billing_access import reconcile
    dry_run = str(request.args.get('dry_run') or '').lower() in ('1', 'true', 'yes')
    conn = get_db_connection()
    try:
        return jsonify({'success': True, 'dry_run': dry_run, **reconcile(conn, stripe, dry_run=dry_run)})
    except Exception as err:
        conn.rollback()
        print(f"[billing] reconcile failed: {err}")
        return jsonify({'success': False, 'error': 'reconcile failed'}), 500
    finally:
        conn.close()


UNPAID_STATUSES = ('past_due', 'unpaid', 'incomplete')


def cancel_unpaid_now(subscription_id):
    """Payment failed: end the subscription today and void the unpaid invoices, so Stripe stops retrying the card.
    Returns how many invoices were voided."""
    try:
        stripe.Subscription.cancel(subscription_id)
    except AttributeError:  # older stripe-python
        stripe.Subscription.delete(subscription_id)
    voided = 0
    for status in ('open', 'uncollectible'):
        try:
            invoices = stripe.Invoice.list(subscription=subscription_id, status=status, limit=10)
        except Exception as err:
            print(f"[billing] invoice lookup failed for {subscription_id}: {err}")
            continue
        for inv in invoices.get('data') or []:
            try:
                stripe.Invoice.void_invoice(inv['id'])
                voided += 1
            except Exception as err:
                print(f"[billing] void failed for {inv.get('id')}: {err}")
    return voided


def _creator_billing_row(cursor, creator_id):
    cursor.execute(
        '''
        SELECT c.id, c.username, c.stripe_subscription_id, c.stripe_customer_id,
               c.subscription_tier, c.subscription_status, c.subscription_started_at, u.email
        FROM creators c
        JOIN users u ON u.id = c.user_id
        WHERE c.id = %s
        ''',
        (creator_id,),
    )
    return cursor.fetchone()


def _require_paid_creator():
    creator_id = get_creator_id_from_session()
    if not creator_id:
        return None, (jsonify({'error': 'Not authenticated'}), 401)
    conn = get_db_connection()
    cursor = conn.cursor(cursor_factory=RealDictCursor)
    from services.subscription_retention import ensure_cancel_retention_schema
    ensure_cancel_retention_schema(conn)
    creator = _creator_billing_row(cursor, creator_id)
    if not creator:
        cursor.close()
        conn.close()
        return None, (jsonify({'error': 'Creator not found'}), 404)
    paused = creator.get('subscription_status') == 'paused'
    if not paused and (creator.get('subscription_tier') or 'free') != 'pro':
        from services.retention_context import open_pause
        paused = bool(open_pause(conn, creator_id))  # the Stripe webhook may have reset the status
    # A failed payment takes Pro away but Stripe keeps the subscription and retries the card: those creators must
    # be able to cancel too (it's the moment they most want to).
    unpaid = (creator.get('subscription_status') or '') in UNPAID_STATUSES and bool(creator.get('stripe_subscription_id'))
    if (creator.get('subscription_tier') or 'free') != 'pro' and not paused and not unpaid:
        cursor.close()
        conn.close()
        return None, (jsonify({'error': 'No paid subscription to cancel'}), 400)
    if not creator.get('stripe_subscription_id'):
        cursor.close()
        conn.close()
        return None, (jsonify({'error': 'No Stripe subscription on this account'}), 400)
    return (conn, cursor, creator), None


def _unstrike_cancel(subscription_id):
    sub = stripe.Subscription.modify(subscription_id, cancel_at_period_end=False)
    try:
        from services.billing_access import set_cancel_flag
        conn = get_db_connection()
        try:
            set_cancel_flag(conn, False, subscription_id=subscription_id)
        finally:
            conn.close()
    except Exception as err:
        print(f"[billing] cancel flag not cleared: {err}")
    return sub


def _save_plan(conn, creator, reason, sub):
    """The cancel screen for this reason: real 30-day numbers and the offers that fit them."""
    from services import retention_context as rc
    from services.subscription_retention import offer_for_reason, subscription_price_snapshot

    amount, interval = subscription_price_snapshot(sub)
    ctx = rc.load(conn, creator['id'])
    status = sub.get('status') if hasattr(sub, 'get') else getattr(sub, 'status', None)
    pause_ok = (interval in ('month', 'monthly') and status == 'active'
                and (creator.get('subscription_tier') or 'free') == 'pro' and not rc.open_pause(conn, creator['id']))
    price_hold_ok = offer_for_reason('too_expensive', amount, interval) == 'price_hold'
    out = rc.plan(reason, ctx, price_hold_ok=price_hold_ok, pause_ok=pause_ok)
    return out, {**ctx, 'situation': out['situation']}


def _retrieve_sub(creator):
    return stripe.Subscription.retrieve(creator['stripe_subscription_id'], expand=['items.data.price'])


@subscription_bp.route('/retention-context', methods=['GET'])
def retention_context():
    """What Pro did for this creator in the last 30 days (the cancel screen's numbers)."""
    packed, err = _require_paid_creator()
    if err:
        return err
    conn, cursor, creator = packed
    try:
        from services import retention_context as rc
        ctx = rc.load(conn, creator['id'])
        return jsonify({'success': True, 'context': {**ctx, 'situation': rc.situation(ctx)}})
    except Exception as e:
        print(f"[retention] context failed: {e}")
        return jsonify({'error': 'Could not load your numbers'}), 500
    finally:
        cursor.close()
        conn.close()


@subscription_bp.route('/cancel-flow/reason', methods=['POST'])
def cancel_flow_reason():
    """Log why they want to leave and return the matching screen: their numbers plus the fix that fits."""
    packed, err = _require_paid_creator()
    if err:
        return err
    conn, cursor, creator = packed
    try:
        from services.subscription_retention import CANCEL_REASONS, HOLD_MONTHS, log_retention_event

        reason = ((request.json or {}).get('reason') or '').strip()
        if reason not in CANCEL_REASONS:
            return jsonify({'error': 'Pick a cancel reason'}), 400
        out, ctx = _save_plan(conn, creator, reason, _retrieve_sub(creator))
        offer = out['offers'][0] if out['offers'] else None
        log_retention_event(cursor, creator['id'], reason, offer, 'viewed_offer', context=ctx)
        conn.commit()
        return jsonify({
            'reason': reason,
            'offer': offer,
            'offers': out['offers'],
            'headline': out['headline'],
            'body': out['body'],
            'context': ctx,
            'hold_months': HOLD_MONTHS,
            'hold_price': 12,
            'resume_price': 19,
        })
    except Exception as e:
        print(f"[retention] cancel-flow reason failed: {e}")
        return jsonify({'error': 'Could not start cancel flow'}), 500
    finally:
        cursor.close()
        conn.close()


@subscription_bp.route('/cancel-flow/accept', methods=['POST'])
def cancel_flow_accept():
    """Take a save offer instead of canceling. Never a credit or free days."""
    packed, err = _require_paid_creator()
    if err:
        return err
    conn, cursor, creator = packed
    try:
        from services import retention_context as rc
        from services.subscription_retention import (
            get_or_create_retention_coupon,
            log_retention_event,
            period_end_datetime,
            price_hold_creator_email_html,
            talent_manager_creator_email_html,
            talent_manager_team_email_html,
        )

        body = request.json or {}
        reason = (body.get('reason') or '').strip()
        offer = (body.get('offer') or '').strip()
        if offer == 'talent_manager':
            offer = 'outreach_review'
        sub = _retrieve_sub(creator)
        out, ctx = _save_plan(conn, creator, reason, sub)
        if offer not in out['offers']:
            return jsonify({'error': 'That save offer is not available for this reason'}), 400

        if getattr(sub, 'cancel_at_period_end', False) or (
            hasattr(sub, 'get') and sub.get('cancel_at_period_end')
        ):
            _unstrike_cancel(creator['stripe_subscription_id'])
        cursor.execute(
            "UPDATE creators SET subscription_ends_at = NULL WHERE id = %s AND subscription_status <> 'paused'",
            (creator['id'],),
        )
        reply = {'success': True, 'offer': offer}
        name, email = creator.get('username'), creator.get('email')

        if offer == 'price_hold':
            stripe.Subscription.modify(creator['stripe_subscription_id'], coupon=get_or_create_retention_coupon(stripe),
                                       cancel_at_period_end=False)
            _send_creator_resend(email, 'Pro is $12/month for the next 3 months', price_hold_creator_email_html(name))
            reply['message'] = 'Next 3 months of Pro are $12. Then it returns to $19.'
        elif offer == 'outreach_review':
            _send_creator_resend(email, 'A person is reviewing your outreach this week',
                                 talent_manager_creator_email_html(name))
            _send_creator_resend('team@newcollab.co', f"Outreach review save: @{name or creator['id']}",
                                 talent_manager_team_email_html(creator, ctx))
            reply['message'] = 'Someone on our team reviews your kit, pitch facts and brand list this week.'
        elif offer == 'connect_gmail':
            from services.polly_gmail import auth_url
            reply['redirect'] = auth_url(creator['id'])
            reply['message'] = 'Connect Gmail and your first pitches go out within the hour.'
        elif offer == 'autopilot_on':
            from services.polly_autopilot import set_enabled
            set_enabled(conn, creator['id'], True)
            reply['message'] = 'Autopilot is on. Polly sends your pitches every weekday from your Gmail.'
        elif offer == 'pause':
            window = rc.schedule_pause(conn, stripe, creator, period_end_datetime(sub))
            reply['pause'] = {k: v.isoformat() for k, v in window.items() if k != 'stripe_resumes_at'}
            reply['message'] = (f"Paused from {window['starts_at'].strftime('%B %-d')} to "
                                f"{window['resumes_at'].strftime('%B %-d')}. No charge in between.")
        log_retention_event(cursor, creator['id'], reason, offer, 'accepted', context=ctx)
        conn.commit()
        return jsonify(reply)
    except Exception as e:
        print(f"[retention] cancel-flow accept failed: {e}")
        import traceback
        traceback.print_exc()
        return jsonify({'error': 'Could not apply that offer'}), 500
    finally:
        cursor.close()
        conn.close()


@subscription_bp.route('/pause/resume', methods=['POST'])
def pause_resume():
    """Undo a pause. During the paused month this starts a new paid month today."""
    packed, err = _require_paid_creator()
    if err:
        return err
    conn, cursor, creator = packed
    try:
        from services import retention_context as rc
        pause = rc.resume_now(conn, stripe, creator['id'])
        if not pause:
            return jsonify({'error': 'Pro is not paused'}), 400
        return jsonify({'success': True, 'message': 'Pro is back on. Polly picks up where she left off.'})
    except Exception as e:
        print(f"[retention] resume failed: {e}")
        return jsonify({'error': 'Could not resume Pro'}), 500
    finally:
        cursor.close()
        conn.close()


@subscription_bp.route('/admin/retention-report', methods=['GET'])
def admin_retention_report():
    """Cancels split into never sent / sent, no replies / had replies, plus accepted saves."""
    from routes.admin_email import admin_required

    @admin_required
    def _report():
        conn = get_db_connection()
        try:
            from services.retention_context import churn_report
            from services.subscription_retention import ensure_cancel_retention_schema
            ensure_cancel_retention_schema(conn)
            return jsonify({'success': True, **churn_report(conn, request.args.get('days', 90, type=int))})
        finally:
            conn.close()
    return _report()


@subscription_bp.route('/cancel-flow/confirm', methods=['POST'])
def cancel_flow_confirm():
    """Cancel at period end after they decline save offers (or had none)."""
    packed, err = _require_paid_creator()
    if err:
        return err
    conn, cursor, creator = packed
    try:
        from services.subscription_retention import (
            log_retention_event,
            period_end_datetime,
        )

        reason = ((request.json or {}).get('reason') or '').strip() or 'other'
        try:
            from services import retention_context as rc
            ctx = rc.load(conn, creator['id'])
            ctx['situation'] = rc.situation(ctx)
        except Exception as err:
            print(f"[retention] cancel context skipped: {err}")
            conn.rollback()
            ctx = None
        if (creator.get('subscription_status') or '') in UNPAID_STATUSES:
            # Nothing paid to keep: cancel now and stop the retries.
            voided = cancel_unpaid_now(creator['stripe_subscription_id'])
            cursor.execute(
                '''
                UPDATE creators
                SET subscription_tier = 'free', unlocks_tier = 'free', subscription_status = 'canceled',
                    subscription_ends_at = NOW()
                WHERE id = %s
                ''',
                (creator['id'],),
            )
            log_retention_event(cursor, creator['id'], reason, None, 'canceled',
                                context={**(ctx or {}), 'unpaid_cancel': True, 'invoices_voided': voided})
            conn.commit()
            return jsonify({
                'success': True,
                'cancel_scheduled': False,
                'canceled_now': True,
                'ends_at': None,
                'message': 'Your subscription is cancelled. We won\'t try your card again.',
            })
        if (creator.get('subscription_status') or '') == 'trialing':
            # A free trial: nothing paid, so it ends today instead of keeping Pro until the trial date.
            from services.billing_access import end_cancelled_trial
            if not end_cancelled_trial(conn, stripe, creator['stripe_subscription_id'], creator['id']):
                return jsonify({'error': 'Could not cancel your trial. Try again.'}), 500
            log_retention_event(cursor, creator['id'], reason, None, 'canceled',
                                context={**(ctx or {}), 'trial_cancel': True})
            conn.commit()
            return jsonify({
                'success': True,
                'cancel_scheduled': False,
                'canceled_now': True,
                'ends_at': None,
                'message': 'Your free trial is cancelled and you won\'t be charged. You\'re back on the Free plan.',
            })
        sub = stripe.Subscription.modify(
            creator['stripe_subscription_id'],
            cancel_at_period_end=True,
        )
        ends_at = period_end_datetime(sub)
        cursor.execute(
            '''
            UPDATE creators
            SET subscription_ends_at = COALESCE(%s, subscription_ends_at)
            WHERE id = %s
            ''',
            (ends_at, creator['id']),
        )
        log_retention_event(cursor, creator['id'], reason, None, 'canceled', context=ctx)
        conn.commit()
        try:
            from services.billing_access import set_cancel_flag, stripe_cancel_scheduled
            set_cancel_flag(conn, True, creator_id=creator['id'])
        except Exception as err:
            print(f"[billing] cancel flag not saved: {err}")
            conn.rollback()
        return jsonify({
            'success': True,
            'cancel_scheduled': True,
            'ends_at': ends_at.isoformat() if ends_at else None,
            'message': 'Pro stays on until the end of the period you already paid for.',
        })
    except Exception as e:
        print(f"[retention] cancel-flow confirm failed: {e}")
        import traceback
        traceback.print_exc()
        return jsonify({'error': 'Could not schedule cancellation'}), 500
    finally:
        cursor.close()
        conn.close()


@subscription_bp.route('/webhook', methods=['POST'])
def stripe_webhook():
    """Handle Stripe webhook events for subscriptions"""
    payload = request.data
    sig_header = request.headers.get('Stripe-Signature')

    try:
        webhook_secret = os.getenv('STRIPE_WEBHOOK_SECRET_SUBSCRIPTION')
        if not webhook_secret:
            print("⚠️  STRIPE_WEBHOOK_SECRET_SUBSCRIPTION not set, skipping signature verification")
            event = stripe.Event.construct_from(request.json, stripe.api_key)
        else:
            event = stripe.Webhook.construct_event(
                payload, sig_header, webhook_secret
            )
    except Exception as e:
        print(f"❌ Webhook signature verification failed: {e}")
        return jsonify({'error': str(e)}), 400

    print(f"📨 Received Stripe webhook: {event['type']}")

    try:
        # Handle successful checkout
        if event['type'] == 'checkout.session.completed':
            session = event['data']['object']
            meta = session.get('metadata') or {}
            if meta.get('product') == 'brand_gifted_ugc' or not meta.get('tier'):
                print("Skipping non-subscription checkout in subscription webhook")
                return jsonify({'success': True}), 200

            creator_id = meta.get('creator_id')
            tier = meta.get('tier')
            subscription_id = session.get('subscription')
            customer_id = session.get('customer')
            amount_total = session.get('amount_total', 0)  # In cents
            is_trial = meta.get('trial') == '7' or (amount_total or 0) == 0
            sub_status = 'trialing' if is_trial else 'active'

            if is_trial and subscription_id:
                # Same $1 card check as the success page (runs once: the result is saved on the subscription).
                from services.card_check import verify_trial_card
                check = verify_trial_card(stripe, subscription_id, creator_id)
                if not check.get('ok'):
                    print(f"💳 Free week not started for creator {creator_id}: card declined ({check.get('reason')})")
                    return jsonify({'success': True, 'card_declined': True}), 200

            print(f"✅ Checkout completed for creator {creator_id} - {tier} ({sub_status})")

            conn = get_db_connection()
            cursor = conn.cursor(cursor_factory=RealDictCursor)

            # Update subscription and fetch creator data for notification
            cursor.execute('''
                UPDATE creators
                SET subscription_tier = %s,
                    subscription_status = %s,
                    stripe_subscription_id = %s,
                    stripe_customer_id = %s,
                    subscription_started_at = NOW()
                WHERE id = %s
                RETURNING id, username, followers_count
            ''', (tier, sub_status, subscription_id, customer_id, creator_id))
            updated_creator = cursor.fetchone()

            # Fetch email from users table
            cursor.execute('''
                SELECT u.email FROM users u
                JOIN creators c ON c.user_id = u.id
                WHERE c.id = %s
            ''', (creator_id,))
            user_row = cursor.fetchone()

            # AUTO-APPROVE PRO SUBSCRIBERS (Skip the waitlist)
            if tier == 'pro':
                cursor.execute("""
                    UPDATE creators
                    SET approval_status = 'pro_approved',
                        approved_at = NOW(),
                        approved_by = NULL
                    WHERE id = %s AND approval_status = 'pending'
                    RETURNING id
                """, (creator_id,))

                was_pending = cursor.fetchone()

                if was_pending:
                    # Log to audit table
                    cursor.execute("""
                        INSERT INTO creator_approval_audit
                        (creator_id, admin_user_id, previous_status, new_status, reason, metadata)
                        VALUES (%s, NULL, 'pending', 'pro_approved', %s, %s)
                    """, (
                        creator_id,
                        f'Auto-approved via {tier.upper()} subscription',
                        json.dumps({
                            "auto_approved": True,
                            "tier": tier,
                            "subscription_id": subscription_id
                        })
                    ))
                    print(f"⚡ Creator {creator_id} auto-approved via {tier.upper()} subscription!")
                    if user_row and user_row.get('email'):
                        from waitlist_emails import send_waitlist_email
                        send_waitlist_email(
                            'approved',
                            email=user_row.get('email'),
                            name=updated_creator.get('username') if updated_creator else 'there',
                            as_pro=True,
                            creator_id=creator_id,
                        )

            conn.commit()
            cursor.close()
            _log_checkout_source(conn, creator_id, meta, session.get('id'))
            if meta.get('trial') and creator_id:
                try:
                    from services.pro_trial import send_trial_started
                    send_trial_started(conn, int(creator_id))
                except Exception as err:
                    print(f"[subscription] trial welcome skipped: {err}")
                    conn.rollback()
            conn.close()

            print(f"✅ Updated creator {creator_id} to {tier} tier")

            # Send GA4 pro_upgrade event for revenue attribution
            send_ga4_event(
                client_id=customer_id or f"creator_{creator_id}",
                event_name="pro_upgrade",
                params={
                    "tier": tier,
                    "creator_id": str(creator_id),
                    "currency": "USD",
                    "value": amount_total / 100,  # Convert cents to dollars
                    "transaction_id": subscription_id or session.get('id'),
                }
            )

            # Send internal notification to team@newcollab.co
            interval = session['metadata'].get('interval', 'monthly')
            creator_data = {
                'id': creator_id,
                'username': updated_creator.get('username') if updated_creator else 'Unknown',
                'email': user_row.get('email') if user_row else 'Unknown',
                'followers': updated_creator.get('followers_count', 0) if updated_creator else 0
            }
            send_pro_subscriber_notification(creator_data, tier, amount_total, interval)

            if user_row and user_row.get('email') and not is_trial:
                from services.subscription_retention import activation_email
                welcome_subject, welcome_html = activation_email(
                    creator_id=creator_id,
                    name=updated_creator.get('username') if updated_creator else None,
                )
                _send_creator_resend(user_row.get('email'), welcome_subject, welcome_html)

        elif event['type'] == 'checkout.session.expired':
            from services.checkout_recovery import handle_expired_session

            conn = get_db_connection()
            try:
                outcome = handle_expired_session(conn, event['data']['object'])
                print(f"[retention] checkout expired: {outcome}")
            finally:
                conn.close()

        # Handle subscription deleted/canceled
        elif event['type'] == 'customer.subscription.deleted':
            subscription = event['data']['object']
            subscription_id = subscription['id']

            print(f"❌ Subscription {subscription_id} canceled")

            conn = get_db_connection()
            cursor = conn.cursor()
            cursor.execute('''
                UPDATE creators
                SET subscription_tier = 'free',
                    unlocks_tier = 'free',
                    subscription_status = 'canceled',
                    subscription_ends_at = NOW()
                WHERE stripe_subscription_id = %s
            ''', (subscription_id,))
            conn.commit()
            cursor.close()
            conn.close()

            print(f"✅ Downgraded creator to free tier")

        # Handle subscription updated
        elif event['type'] == 'customer.subscription.updated':
            from services.subscription_retention import (
                period_end_datetime,
                should_downgrade_on_status,
            )

            subscription = event['data']['object']
            subscription_id = subscription['id']
            status = subscription['status']
            ends_at = period_end_datetime(subscription)

            print(f"🔄 Subscription {subscription_id} updated to {status}")

            conn = get_db_connection()
            try:
                from services.billing_access import set_cancel_flag, stripe_cancel_scheduled
                set_cancel_flag(conn, stripe_cancel_scheduled(subscription), subscription_id=subscription_id)
            except Exception as err:
                print(f"[billing] cancel flag sync skipped: {err}")
                conn.rollback()
            cursor = conn.cursor()
            from services.billing_access import cancelled_trial, end_cancelled_trial
            if cancelled_trial(subscription):
                # Cancelled during the free trial (here or in Stripe's portal): end it now, back to Free.
                end_cancelled_trial(conn, stripe, subscription_id)
            elif should_downgrade_on_status(status):
                cursor.execute('''
                    UPDATE creators
                    SET subscription_tier = 'free',
                        unlocks_tier = 'free',
                        subscription_status = %s,
                        subscription_ends_at = NOW()
                    WHERE stripe_subscription_id = %s
                ''', (status, subscription_id))
            elif status == 'past_due':
                # Access is decided by invoice.payment_failed / the hourly reconcile (grace for paying members,
                # none for a trial whose first charge failed): only record the status here.
                cursor.execute('''
                    UPDATE creators
                    SET subscription_status = 'past_due',
                        subscription_ends_at = COALESCE(%s, subscription_ends_at)
                    WHERE stripe_subscription_id = %s
                ''', (ends_at, subscription_id))
            elif status in ('active', 'trialing') and not subscription.get('pause_collection'):
                from services.billing_access import ensure_columns as ensure_billing_columns, restore
                ensure_billing_columns(conn)
                cursor.execute('SELECT id FROM creators WHERE stripe_subscription_id = %s', (subscription_id,))
                for (cid,) in cursor.fetchall():
                    restore(conn, cid, status, ends_at)
            else:
                cursor.execute('''
                    UPDATE creators
                    SET subscription_status = %s,
                        subscription_ends_at = COALESCE(%s, subscription_ends_at)
                    WHERE stripe_subscription_id = %s
                ''', (status, ends_at, subscription_id))
            conn.commit()
            cursor.close()
            conn.close()

        elif event['type'] in ('invoice.payment_failed', 'invoice.payment_action_required'):
            from services.subscription_retention import (
                action_required_email_html,
                dunning_email_html,
                dunning_key_for,
                invoice_amount_label,
                invoice_customer_id,
                invoice_subscription_id,
            )

            invoice = event['data']['object']
            sub_id = invoice_subscription_id(invoice)
            cust_id = invoice_customer_id(invoice)
            key = dunning_key_for(event['type'], invoice)

            conn = get_db_connection()
            cursor = conn.cursor(cursor_factory=RealDictCursor)
            creator = _creator_by_stripe(cursor, sub_id, cust_id)
            access = None
            if creator and event['type'] == 'invoice.payment_failed':
                from services.billing_access import on_payment_failed
                # A trial whose first charge failed loses Pro now; a paying member keeps it for the grace period.
                # The payment email below goes out whatever happens here.
                try:
                    access = on_payment_failed(conn, stripe, creator['id'], sub_id)
                except Exception as access_err:
                    conn.rollback()
                    print(f"[billing] access update after failed payment skipped: {access_err}")
            if creator and key and creator.get('email'):
                label = invoice_amount_label(invoice)
                pay_url = invoice.get('hosted_invoice_url')
                if key == 'action_required':
                    subject = 'Confirm your Pro payment'
                    html = action_required_email_html(creator.get('username'), label, pay_url)
                elif key == 'dunning_final' or access == 'locked':
                    subject = 'Your Pro has switched off'
                    html = dunning_email_html(creator.get('username'), label, pay_url, final=True)
                else:
                    subject = 'Your Pro payment didn\'t go through'
                    html = dunning_email_html(creator.get('username'), label, pay_url)
                if _send_creator_resend(creator['email'], subject, html):
                    try:
                        stripe.Invoice.modify(invoice['id'], metadata={key: '1'})
                    except Exception as meta_err:
                        print(f"[retention] could not stamp invoice metadata: {meta_err}")
            cursor.close()
            conn.close()

        elif event['type'] in ('invoice.paid', 'invoice.payment_succeeded'):
            invoice = event['data']['object']
            # A real payment on a Pro subscription: Pro back on (after a failed renewal or a locked trial).
            if int(invoice.get('amount_paid') or 0) > 0:
                from services.billing_access import on_payment_succeeded
                from services.subscription_retention import invoice_customer_id, invoice_subscription_id

                pconn = get_db_connection()
                try:
                    pcur = pconn.cursor(cursor_factory=RealDictCursor)
                    sub_ref = invoice_subscription_id(invoice)
                    paid_creator = _creator_by_stripe(pcur, sub_ref, None) if sub_ref else None
                    if paid_creator:
                        on_payment_succeeded(pconn, paid_creator['id'])
                except Exception as access_err:
                    pconn.rollback()
                    print(f"[billing] restore after payment skipped: {access_err}")
                finally:
                    pconn.close()
            # Promote Newcollab: a referred creator's first Pro renewal earns their referrer the bonus (once).
            if invoice.get('billing_reason') == 'subscription_cycle':
                from services.subscription_retention import invoice_customer_id, invoice_subscription_id
                from services.ugc_program import record_renewal

                conn = get_db_connection()
                try:
                    cursor = conn.cursor(cursor_factory=RealDictCursor)
                    creator = _creator_by_stripe(cursor, invoice_subscription_id(invoice), invoice_customer_id(invoice))
                    if creator:
                        cursor.execute('SELECT user_id FROM creators WHERE id = %s', (creator['id'],))
                        row = cursor.fetchone()
                        if row and row.get('user_id'):
                            record_renewal(conn, row['user_id'])
                except Exception as bonus_err:
                    conn.rollback()
                    print(f"[promote] renewal bonus skipped: {bonus_err}")
                finally:
                    conn.close()

        return jsonify({'success': True}), 200

    except Exception as e:
        print(f"❌ Error processing webhook: {e}")
        import traceback
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500
