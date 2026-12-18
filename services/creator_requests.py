"""Brand -> creator requests from a creator's portfolio ("Get in touch", /for-brands?creator=<username>).

Dec 2026: the "Get in touch" button dropped brand managers into a generic 3-step signup wizard that never mentioned the
creator. Now the brand sends first and the account comes as a side effect:

1. create()   work email (or Google) + collab type (gifted / paid) + a short note. The brand account is found or created
              silently (pending, like every brand signup). Google-verified senders are delivered at once; an email
              sender gets a one-click confirm link first, so nobody can message creators in someone else's name.
2. confirm()  the emailed link: marks the request confirmed, delivers it to the creator and signs the brand in
              (no password) on their workspace.
3. deliver()  the creator gets an email with the brand's note (reply-to: the brand) and a Polly note in the app.
4. The confirmation screen offers to turn the same note into an open campaign other creators can apply to; it goes
   through the normal campaign submission (pending until the team publishes it).
"""

from __future__ import annotations

import os
import re
from urllib.parse import quote
import secrets
from datetime import datetime, timedelta, timezone
from html import escape
from typing import Any, Callable, Dict, List, Optional

from psycopg2.extras import RealDictCursor

GIFTED, PAID = "gifted", "paid"
TYPES = (GIFTED, PAID)
TOKEN_TTL = timedelta(days=7)
PER_EMAIL_PER_DAY = 5
NOTE_MAX = 1200

DDL = """
CREATE TABLE IF NOT EXISTS creator_requests (
    id SERIAL PRIMARY KEY,
    creator_id INTEGER NOT NULL,
    brand_id INTEGER,
    brand_user_id INTEGER,
    email TEXT NOT NULL,
    collab_type TEXT NOT NULL,
    note TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'awaiting_confirm',   -- awaiting_confirm | sent
    token TEXT UNIQUE NOT NULL,
    verified_by TEXT,                                   -- google | email
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    confirmed_at TIMESTAMPTZ,
    delivered_at TIMESTAMPTZ,
    opportunity_id INTEGER
)
"""


class RequestError(Exception):
    def __init__(self, message: str, code: str = "BAD_REQUEST", status: int = 400):
        super().__init__(message)
        self.code, self.status = code, status


def ensure_table(conn) -> None:
    conn.cursor().execute(DDL)
    conn.commit()


def default_note(first: str, collab_type: str) -> str:
    who = first or "there"
    if collab_type == PAID:
        return (f"Hi {who}, we're looking for 2-3 UGC videos for an upcoming campaign and love your style. "
                "Could we share our brief and budget?")
    return f"Hi {who}, we love your content and would love to send you our product for an honest video. Interested?"


def find_creator(conn, username: str) -> Optional[Dict[str, Any]]:
    handle = re.sub(r"[^a-z0-9._-]", "", str(username or "").lower().lstrip("@"))
    if not handle:
        return None
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("""SELECT c.id, c.username, c.user_id, u.email, u.first_name
                   FROM creators c JOIN users u ON u.id = c.user_id
                   WHERE LOWER(c.username) = %s OR LOWER(COALESCE(c.kit_slug, '')) = %s
                   ORDER BY (LOWER(c.username) = %s) DESC LIMIT 1""", (handle, handle, handle))
    row = cur.fetchone()
    return dict(row) if row else None


def _sent_today(conn, email: str) -> int:
    cur = conn.cursor()
    cur.execute("SELECT COUNT(*) FROM creator_requests WHERE email = %s AND created_at > NOW() - INTERVAL '1 day'",
                (email,))
    return int(cur.fetchone()[0])


def _brand_account(conn, email: str, method: str) -> Dict[str, Any]:
    """The brand behind this work email: found, or created pending (website from the email's domain)."""
    from services import brand_workspace as ws

    existing = ws.find_user(conn, email)
    if existing:
        if existing.get("role") != "brand":
            raise RequestError("This email belongs to a creator account. Use your brand's work email.",
                               "CREATOR_ACCOUNT", 409)
        brand = ws.brand_for_user(conn, existing["id"])
        if not brand:
            raise RequestError("No brand found for this account.", "NO_BRAND", 409)
        return {"user_id": int(existing["id"]), "brand_id": int(brand["id"]), "new": False}
    domain = email.split("@")[-1].lower()
    website = f"https://{domain}"
    gate = ws.new_brand_signup_error(email, website)
    if gate:
        raise RequestError(gate, "NOT_A_BRAND", 400)
    placeholder = f"CREATOR_REQUEST_{secrets.token_hex(16)}"  # users.password is NOT NULL; they sign in by link
    ids = ws.create_brand_account(conn, email=email, password_hash=placeholder, website=website,
                                  source="creator_request", method=method)
    return {**ids, "new": True}


def create(conn, *, username: str, email: str, collab_type: str, note: str, verified_by: str = "email",
           mailer: Optional[Callable] = None) -> Dict[str, Any]:
    from services import brand_workspace as ws

    ensure_table(conn)
    creator = find_creator(conn, username)
    if not creator:
        raise RequestError("We couldn't find this creator.", "NO_CREATOR", 404)
    email = ws.clean_email(email)
    if not re.match(r"^[^@\s]+@[^@\s]+\.[a-z]{2,}$", email or "", re.I):
        raise RequestError("Add your work email.", "EMAIL", 400)
    if ws.is_free_mail(email):  # Google sign-ins too: a personal Gmail is not a brand
        raise RequestError("Use your brand's Google Workspace account, not a personal Gmail."
                           if verified_by == "google" else "Use your brand's work email (like you@yourbrand.com).",
                           "NOT_A_BRAND", 400)
    collab_type = collab_type if collab_type in TYPES else GIFTED
    note = " ".join(str(note or "").split())[:NOTE_MAX] or default_note(creator.get("first_name") or "", collab_type)
    if _sent_today(conn, email) >= PER_EMAIL_PER_DAY:
        raise RequestError("You've sent a lot of requests today. Try again tomorrow.", "RATE_LIMIT", 429)
    account = _brand_account(conn, email, "google" if verified_by == "google" else "creator_request")
    token = secrets.token_urlsafe(32)
    cur = conn.cursor()
    cur.execute("""INSERT INTO creator_requests (creator_id, brand_id, brand_user_id, email, collab_type, note, token,
                                                 verified_by)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
                (creator["id"], account["brand_id"], account["user_id"], email, collab_type, note, token, verified_by))
    req_id = int(cur.fetchone()[0])
    conn.commit()
    req = load(conn, req_id)
    if verified_by == "google":
        deliver(conn, req, mailer=mailer)
    else:
        (mailer or _send)(email, *confirm_email(req, creator))
    founder_alert(conn, req_id, "new", new_account=account["new"])
    return {"id": req_id, "token": token, "status": "sent" if verified_by == "google" else "awaiting_confirm",
            "brand_id": account["brand_id"], "user_id": account["user_id"], "new_account": account["new"],
            "creator": {"username": creator["username"], "first_name": creator.get("first_name") or ""}}


def load(conn, req_id: int) -> Optional[Dict[str, Any]]:
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("SELECT * FROM creator_requests WHERE id = %s", (int(req_id),))
    row = cur.fetchone()
    return dict(row) if row else None


def by_token(conn, token: str) -> Optional[Dict[str, Any]]:
    ensure_table(conn)
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("SELECT * FROM creator_requests WHERE token = %s", (str(token or ""),))
    row = cur.fetchone()
    return dict(row) if row else None


def _fresh(req: Dict[str, Any], now: Optional[datetime] = None) -> bool:
    created = req.get("created_at")
    if not created:
        return False
    if getattr(created, "tzinfo", None) is None:
        created = created.replace(tzinfo=timezone.utc)
    return (now or datetime.now(timezone.utc)) - created <= TOKEN_TTL


def confirm(conn, token: str, mailer: Optional[Callable] = None,
            now: Optional[datetime] = None) -> Dict[str, Any]:
    """The emailed link: deliver once, and return who to sign in."""
    req = by_token(conn, token)
    if not req or not _fresh(req, now):
        raise RequestError("This link has expired. Send your request again from the creator's page.", "EXPIRED", 410)
    if not req.get("confirmed_at"):
        conn.cursor().execute("UPDATE creator_requests SET confirmed_at = NOW() WHERE id = %s", (req["id"],))
        conn.commit()
    if req.get("status") != "sent":
        deliver(conn, load(conn, req["id"]), mailer=mailer)
        founder_alert(conn, req["id"], "confirmed")
    return {"user_id": req["brand_user_id"], "brand_id": req["brand_id"], "request_id": req["id"]}


def deliver(conn, req: Dict[str, Any], mailer: Optional[Callable] = None,
            note_fn: Optional[Callable] = None) -> None:
    """Email the creator (reply-to the brand) and leave a Polly note in their app."""
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("""SELECT c.id, c.username, u.email, u.first_name FROM creators c JOIN users u ON u.id = c.user_id
                   WHERE c.id = %s""", (req["creator_id"],))
    creator = dict(cur.fetchone() or {})
    cur.execute("SELECT name, website FROM brands WHERE id = %s", (req.get("brand_id"),))
    brand = dict(cur.fetchone() or {})
    brand_name = brand.get("name") or req["email"].split("@")[-1]
    subject, html = creator_email(req, brand_name, creator.get("first_name") or "")
    if creator.get("email"):
        (mailer or _send)(creator["email"], subject, html, reply_to=req["email"])
    try:
        if note_fn is None:
            from services.polly_autopilot import post_thread_note as note_fn
        kind = "their product" if req["collab_type"] == GIFTED else "paid UGC"
        note_fn(conn, creator["id"], f"**{brand_name}** wants to send you {kind}: \"{req['note'][:240]}\" "
                                     f"Reply to them at {req['email']}.", [],
                dedupe_key=f"creator_request:{req['id']}", within=timedelta(days=30))
    except Exception as err:  # noqa: BLE001  the email is what matters
        print(f"[creator-request] polly note skipped for {req['id']}: {err}")
        conn.rollback()
    conn.cursor().execute("UPDATE creator_requests SET status = 'sent', delivered_at = NOW() WHERE id = %s",
                          (req["id"],))
    conn.commit()


def for_brand(conn, brand_id: int, limit: int = 50) -> List[Dict[str, Any]]:
    """The brand's own requests, newest first, for the workspace list (only ones they confirmed)."""
    ensure_table(conn)
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("""SELECT r.id, r.collab_type, r.note, r.status, r.created_at, r.delivered_at, r.opportunity_id,
                          c.username, u.first_name
                   FROM creator_requests r JOIN creators c ON c.id = r.creator_id JOIN users u ON u.id = c.user_id
                   WHERE r.brand_id = %s AND r.status = 'sent'
                   ORDER BY COALESCE(r.delivered_at, r.created_at) DESC LIMIT %s""", (int(brand_id), int(limit)))
    out = []
    for r in cur.fetchall():
        r = dict(r)
        for k in ("created_at", "delivered_at"):
            r[k] = r[k].isoformat() if r.get(k) else None
        out.append(r)
    return out


def for_creator(conn, creator_id: int, since) -> List[Dict[str, Any]]:
    """Delivered requests to this creator (the activity bell). Never raises: no table yet means none."""
    try:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("""SELECT r.id, r.collab_type, r.note, r.email, r.delivered_at, b.name AS brand_name
                       FROM creator_requests r LEFT JOIN brands b ON b.id = r.brand_id
                       WHERE r.creator_id = %s AND r.status = 'sent' AND r.delivered_at >= %s""",
                    (int(creator_id), since))
        return [dict(r) for r in cur.fetchall()]
    except Exception:  # noqa: BLE001
        conn.rollback()
        return []


def reply_href(req: Dict[str, Any], brand_name: str) -> str:
    what = "your product" if req.get("collab_type") == GIFTED else "your UGC campaign"
    return f"mailto:{req['email']}?subject={quote(f'Re: {what} ({brand_name} x Newcollab)')}"


def link_campaign(conn, req_id: int, opportunity_id: int) -> None:
    conn.cursor().execute("UPDATE creator_requests SET opportunity_id = %s WHERE id = %s", (opportunity_id, req_id))
    conn.commit()


def similar_count(conn, creator_id: int) -> int:
    """Approved creators sharing this creator's first niche: the 'creators like her' number on the upsell."""
    try:
        cur = conn.cursor()
        cur.execute("""SELECT COUNT(*) FROM creators c
                       WHERE c.id <> %s AND COALESCE(c.approval_status, '') IN ('approved', 'pro_approved')
                         AND c.niche IS NOT NULL
                         AND c.niche = (SELECT niche FROM creators WHERE id = %s)""", (creator_id, creator_id))
        return int(cur.fetchone()[0])
    except Exception:  # noqa: BLE001
        conn.rollback()
        return 0


# ----- emails -----------------------------------------------------------------------------------------------------

def _frontend() -> str:
    # The React app, not FRONTEND_URL: in prod that is the marketing site (newcollab.co), which 404s on /for-brands/confirm.
    return (os.getenv("BRAND_APP_URL") or "https://app.newcollab.co").rstrip("/")


def confirm_url(token: str) -> str:
    return f"{_frontend()}/for-brands/confirm?token={token}&utm_source=email&utm_medium=brand&utm_campaign=creator_request"


def confirm_email(req: Dict[str, Any], creator: Dict[str, Any]):
    name = creator.get("first_name") or f"@{creator.get('username')}"
    subject = f"Confirm your request to {name}"
    body = (f"<p>Tap below to send your request to <b>{escape(name)}</b>. It also opens your free brand workspace, "
            "no password needed.</p>"
            f"<p style=\"color:#555\">Your note: \"{escape(req['note'])}\"</p>"
            f"<p><a href=\"{confirm_url(req['token'])}\" style=\"display:inline-block;background:#111827;color:#fff;"
            "padding:12px 20px;border-radius:999px;text-decoration:none;font-weight:600\">Send my request</a></p>"
            "<p style=\"color:#888;font-size:13px\">Didn't ask for this? Ignore this email and nothing is sent.</p>")
    return subject, _wrap(body)


def creator_email(req: Dict[str, Any], brand_name: str, first: str):
    what = "send you their product" if req["collab_type"] == GIFTED else "work with you on paid UGC"
    subject = f"{brand_name} wants to {what}"
    body = (f"<p>Hi {escape(first or 'there')},</p>"
            f"<p><b>{escape(brand_name)}</b> found you through your Newcollab portfolio and wants to {what}.</p>"
            f"<blockquote style=\"margin:0;padding:12px 16px;background:#f6f5f2;border-radius:12px\">"
            f"{escape(req['note'])}</blockquote>"
            f"<p>Just reply to this email to answer them ({escape(req['email'])}).</p>")
    return subject, _wrap(body)


def _wrap(body: str) -> str:
    return ("<div style=\"max-width:560px;margin:0 auto;padding:24px;font-family:-apple-system,Segoe UI,Roboto,"
            "Helvetica,Arial,sans-serif;font-size:15px;line-height:1.6;color:#2b2d33\">" + body + "</div>")


def founder_alert_email(req: Dict[str, Any], event: str, new_account: Optional[bool] = None):
    """(subject, html) for the founder: which brand asked which creator for what, when. Pure."""
    brand = req.get("brand_name") or (req.get("email") or "").split("@")[-1] or "A brand"
    creator = req.get("creator_first_name") or f"@{req.get('creator_username')}"
    kind = "paid UGC" if req.get("collab_type") == "paid" else "gifted product"
    when = req.get("created_at")
    when_s = when.strftime("%b %d, %H:%M UTC") if hasattr(when, "strftime") else str(when or "")
    if event == "confirmed":
        subject = f"Brand request delivered: {brand} -> {creator}"
        status = "Confirmed by the brand and delivered to the creator just now."
    elif req.get("status") == "sent":
        subject = f"New brand request: {brand} -> {creator} ({kind})"
        status = "Delivered to the creator (brand signed in with Google)."
    else:
        subject = f"New brand request: {brand} -> {creator} ({kind}), awaiting confirmation"
        status = "Waiting for the brand to click the confirmation email. The creator hasn't received it yet."
    portfolio = f"https://newcollab.co/kit/{req.get('creator_username')}" if req.get("creator_username") else ""
    rows = [("Brand", f"{brand} ({req.get('brand_website') or 'no website'})"),
            ("Brand email", req.get("email") or ""),
            ("Account", "" if new_account is None else ("New brand account" if new_account else "Existing brand account")),
            ("Creator", f"{creator} (@{req.get('creator_username')}, creator #{req.get('creator_id')})"),
            ("Portfolio", portfolio), ("Type", kind), ("Sent", when_s), ("Status", status),
            ("Note", req.get("note") or "")]
    html = ("<table style=\"font-family:Arial,sans-serif;font-size:14px;border-collapse:collapse\">"
            + "".join(f"<tr><td style=\"padding:4px 12px 4px 0;color:#666;vertical-align:top\">{escape(k)}</td>"
                      f"<td style=\"padding:4px 0\">{escape(str(v))}</td></tr>" for k, v in rows if v)
            + f"</table><p style=\"font-size:12px;color:#888\">Request #{req.get('id')}</p>")
    return subject, html


def founder_alert(conn, req_id: int, event: str, new_account: Optional[bool] = None,
                  mailer: Optional[Callable] = None) -> None:
    """Email the founder about a brand request (Dec 18 2026: requests and new brand accounts went unnoticed for
    weeks). Never raises: the brand's request matters more than the alert."""
    try:
        from services.pro_delivery_watch import founder_email
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("""SELECT r.*, b.name AS brand_name, b.website AS brand_website, c.username AS creator_username,
                              u.first_name AS creator_first_name
                       FROM creator_requests r LEFT JOIN brands b ON b.id = r.brand_id
                       LEFT JOIN creators c ON c.id = r.creator_id LEFT JOIN users u ON u.id = c.user_id
                       WHERE r.id = %s""", (int(req_id),))
        row = cur.fetchone()
        if not row:
            return
        (mailer or _send)(founder_email(), *founder_alert_email(dict(row), event, new_account))
    except Exception as err:  # noqa: BLE001
        print(f"[creator-request] founder alert skipped for {req_id}: {type(err).__name__}: {err}")
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass


def _send(to: str, subject: str, html: str, reply_to: Optional[str] = None) -> None:
    if not to:
        return
    try:
        from services.resend_mail import send_resend_email
        send_resend_email(to, subject, html, tags=[{"name": "type", "value": "creator_request"}],
                          reply_to=reply_to or (os.getenv("BRAND_SCAN_NOTIFY_EMAIL") or "team@newcollab.co").strip())
    except Exception as err:  # noqa: BLE001
        print(f"[creator-request] email skipped to {to}: {type(err).__name__}: {err}")
