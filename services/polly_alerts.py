"""Polly outside Polly: alert emails and one-tap outcomes.

Runs from the Polly cron. Resend only (no SMTP). Every email deep-links back
into Polly with a chip so one tap records the outcome (e.g. "They replied").
"""

from __future__ import annotations
from services.db_ddl import ensure_index

import os
from datetime import datetime, timedelta, timezone
from html import escape
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlencode

from psycopg2.extras import RealDictCursor

from services.waitlist_gate import WAITLISTED_STATUSES, WAITLIST_EXCLUDE_SQL

POLLY_PATH = "/creator/dashboard/for-you"
KIT_VIEW_EMAIL_WINDOW = timedelta(hours=48)
KIT_VIEW_THROTTLE = timedelta(hours=6)
NUDGE_EMAIL_THROTTLE = timedelta(hours=20)
INTRO_EMAIL_AFTER = timedelta(hours=24)
INTRO_EMAIL_WINDOW = timedelta(days=60)

NUDGE_SUBJECTS = {
    "follow_up_d4": "Any reply from {brand}?",
    "follow_up_d10": "Last nudge for {brand}?",
    "follow_up_d14": "{brand} went quiet — here's the next move",
    "reply_needed": "{brand} replied — answer while they're warm",
    "reply_interested": "{brand} is interested. Did you reply?",
    "pr_shipped": "Did your {brand} box arrive?",
    "content_due": "Time to film your {brand} content",
}

BRIEF_EMAIL_EVERY = timedelta(hours=44)
BRIEF_AFTER_DRAFT = timedelta(hours=20)
BRIEF_QUIET_OPEN = timedelta(hours=24)
OTHER_ALERT_GAP = timedelta(hours=12)
MONTH_REPORT_DAYS = (1, 2, 3)
PAYWALL_FOLLOWUP_AFTER = timedelta(hours=2)
PAYWALL_FOLLOWUP_WINDOW = timedelta(hours=48)
PAYWALL_FOLLOWUP_EVERY = timedelta(days=30)
QUOTA_EMAIL_OVERLAP = timedelta(days=3)
CHECKOUT_RECOVERY_OVERLAP = timedelta(days=7)

PRO_LINE = (
    "On Pro ($19/mo) I send up to 20 brand pitches daily for you, each one written "
    "for that brand and sent from your Gmail, with follow-ups on day 4 and day 10. That's daily outreach "
    "you couldn't keep up by hand. Nothing to approve."
)

EMAIL_CHIP_IDS = (
    "checkin_replied", "checkin_quiet", "draft_followup", "checkin_not_sent",
    "pr_arrived", "pr_not_yet", "help_reply", "line_up", "move_on", "need_idea",
    "send_draft",
)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _cursor(conn):
    return conn.cursor(cursor_factory=RealDictCursor)


_ALERT_TABLES_READY = False


def ensure_alert_tables(conn) -> None:
    global _ALERT_TABLES_READY
    if _ALERT_TABLES_READY:
        return
    cur = _cursor(conn)
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS polly_drafts (
            id SERIAL PRIMARY KEY,
            creator_id INTEGER NOT NULL,
            brand_id INTEGER NOT NULL,
            brand_name TEXT,
            drafted_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            credit_used BOOLEAN NOT NULL DEFAULT FALSE,
            handoff_at TIMESTAMPTZ,
            handoff_method TEXT,
            refunded_at TIMESTAMPTZ,
            UNIQUE (creator_id, brand_id)
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS polly_email_log (
            id SERIAL PRIMARY KEY,
            creator_id INTEGER NOT NULL,
            kind TEXT NOT NULL,
            brand_id INTEGER,
            ref_id INTEGER,
            subject TEXT,
            message_id TEXT,
            ok BOOLEAN NOT NULL DEFAULT TRUE,
            error TEXT,
            sent_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    ensure_index(cur, "CREATE INDEX IF NOT EXISTS idx_polly_email_log_creator ON polly_email_log (creator_id, kind, sent_at DESC)")
    conn.commit()
    _ALERT_TABLES_READY = True


# ---------------------------------------------------------------------------
# Drafts: credit tracking + handoff (Open email / Copy email / Copy pitch)
# ---------------------------------------------------------------------------

def record_draft(conn, creator_id: int, brand_id: Any, brand_name: str = "", credit_used: bool = False) -> None:
    try:
        bid = int(brand_id or 0)
    except (TypeError, ValueError):
        bid = 0
    if not creator_id or not bid:
        return
    ensure_alert_tables(conn)
    cur = _cursor(conn)
    cur.execute(
        """
        INSERT INTO polly_drafts (creator_id, brand_id, brand_name, credit_used)
        VALUES (%s, %s, %s, %s)
        ON CONFLICT (creator_id, brand_id) DO UPDATE
        SET credit_used = polly_drafts.credit_used OR EXCLUDED.credit_used,
            brand_name = COALESCE(polly_drafts.brand_name, EXCLUDED.brand_name)
        """,
        (creator_id, bid, (brand_name or "")[:120] or None, bool(credit_used)),
    )
    conn.commit()


def record_handoff(conn, creator_id: int, brand_id: Any, method: str = "") -> bool:
    try:
        bid = int(brand_id or 0)
    except (TypeError, ValueError):
        bid = 0
    if not creator_id or not bid:
        return False
    ensure_alert_tables(conn)
    cur = _cursor(conn)
    cur.execute(
        """
        UPDATE polly_drafts
        SET handoff_at = COALESCE(handoff_at, NOW()),
            handoff_method = COALESCE(handoff_method, %s)
        WHERE creator_id = %s AND brand_id = %s
        """,
        ((method or "")[:24] or None, creator_id, bid),
    )
    conn.commit()
    return bool(cur.rowcount)


# ---------------------------------------------------------------------------
# Emails
# ---------------------------------------------------------------------------

def frontend_url() -> str:
    return (os.getenv("FRONTEND_URL") or "https://app.newcollab.co").rstrip("/")


def chip_link(chip_id: str, task_id: Any = None, brand_id: Any = None, brand_name: str = "", kind: str = "") -> str:
    params = {
        "chip": chip_id,
        "utm_source": "email",
        "utm_medium": "polly_alert",
        "utm_campaign": kind or "polly",
    }
    if task_id:
        params["task_id"] = task_id
    if brand_id:
        params["brand_id"] = brand_id
    if brand_name:
        params["brand_name"] = brand_name
    return f"{frontend_url()}{POLLY_PATH}?{urlencode(params)}"


def upgrade_link(campaign: str) -> str:
    params = {
        "upgrade": "pro",
        "utm_source": "email",
        "utm_medium": "polly_alert",
        "utm_campaign": campaign,
    }
    return f"{frontend_url()}{POLLY_PATH}?{urlencode(params)}"


def _unsubscribe_url(user_id: Any) -> str:
    try:
        from public_routes import make_unsubscribe_token
        backend = (os.getenv("BACKEND_URL") or "https://api.newcollab.co").rstrip("/")
        return f"{backend}/api/public/unsubscribe?uid={user_id}&token={make_unsubscribe_token(str(user_id))}"
    except Exception:
        return ""


def _button(label: str, href: str, primary: bool = False) -> str:
    bg = "#111827" if primary else "#F3F4F6"
    fg = "#FFFFFF" if primary else "#111827"
    return (
        f'<a href="{escape(href, quote=True)}" style="display:inline-block;margin:0 8px 10px 0;'
        f'padding:12px 18px;border-radius:999px;background:{bg};color:{fg};font-weight:600;'
        f'font-size:14px;text-decoration:none;">{escape(label)}</a>'
    )


def render_email(first_name: str, headline: str, body_lines: List[str], buttons: List[Dict[str, str]],
                 unsubscribe_url: str = "", links: Optional[List[Dict[str, str]]] = None) -> str:
    name = escape((first_name or "").strip() or "there")
    paras = "".join(
        f'<p style="margin:0 0 14px 0;font-size:15px;line-height:1.6;color:#374151;">{line}</p>'
        for line in body_lines
    )
    btns = "".join(_button(b["label"], b["href"], primary=(i == 0)) for i, b in enumerate(buttons))
    if links:
        btns += '<p style="margin:4px 0 0 0;font-size:13px;color:#6B7280;">' + " &middot; ".join(
            f'<a href="{escape(l["href"], quote=True)}" style="color:#6B7280;">{escape(l["label"])}</a>'
            for l in links
        ) + "</p>"
    unsub = (
        f'<p style="margin:24px 0 0 0;font-size:12px;color:#9CA3AF;">'
        f'<a href="{escape(unsubscribe_url, quote=True)}" style="color:#9CA3AF;">Unsubscribe</a></p>'
        if unsubscribe_url else ""
    )
    return (
        '<!doctype html><html><body style="margin:0;padding:0;background:#F7F5F0;">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr><td align="center" style="padding:32px 16px;">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:520px;background:#FFFFFF;border-radius:16px;">'
        '<tr><td style="padding:28px 28px 20px 28px;font-family:-apple-system,Segoe UI,Helvetica,Arial,sans-serif;">'
        '<p style="margin:0 0 6px 0;font-size:12px;font-weight:700;letter-spacing:.06em;text-transform:uppercase;color:#C2410C;">Polly</p>'
        f'<h1 style="margin:0 0 16px 0;font-size:22px;line-height:1.3;color:#111827;">{escape(headline)}</h1>'
        f'<p style="margin:0 0 14px 0;font-size:15px;line-height:1.6;color:#374151;">Hey {name},</p>'
        f"{paras}"
        f'<div style="margin-top:8px;">{btns}</div>'
        '<p style="margin:18px 0 0 0;font-size:13px;color:#6B7280;">— Polly, your Newcollab manager</p>'
        f"{unsub}"
        "</td></tr></table></td></tr></table></body></html>"
    )


def kit_view_email(
    first_name: str,
    brand_name: str,
    brand_id: Any,
    is_pro: bool,
    category: str = "",
    unsubscribe_url: str = "",
    followup_at: Optional[datetime] = None,
) -> Dict[str, str]:
    """Pro sees the brand name. Free sees the category and opens Polly to find out who.

    ``followup_at`` set means the pitch went out under 4 days ago: no follow-up button yet.
    """
    if followup_at:
        who = brand_name if is_pro else "A brand you pitched"
        subject = f"{who} just opened your kit"
        lines = [
            f"{escape(who)} opened your Newcollab kit. That's a real look.",
            f"Give them until <strong>{followup_at.strftime('%A')}</strong> to answer. "
            "A bump sooner reads as pushy. I'll have the follow-up ready then.",
        ]
        buttons = [{
            "label": "They already replied",
            "href": chip_link("checkin_replied", brand_id=brand_id, brand_name=brand_name if is_pro else "",
                              kind="kit_view"),
        }]
        links = None
        if not is_pro:
            lines.append("On Pro the brand's name shows right here, and I send up to 20 brand pitches daily for you.")
            links = [{"label": "See what Pro does ($19/mo)", "href": upgrade_link("kit_view_pro")}]
        return {
            "subject": subject,
            "html": render_email(first_name, subject, lines, buttons, unsubscribe_url, links=links),
        }
    if is_pro:
        subject = f"{brand_name} just opened your kit"
        headline = f"{brand_name} opened your kit"
        lines = [
            f"<strong>{escape(brand_name)}</strong> opened your Newcollab kit. That's a real look.",
            "Brands decide fast. A two-line follow-up today beats a perfect one next week — "
            "and follow-ups never use a free pitch.",
        ]
        buttons = [
            {"label": f"Draft {brand_name} follow-up", "href": chip_link("draft_followup", brand_id=brand_id, brand_name=brand_name, kind="kit_view")},
            {"label": "They already replied", "href": chip_link("checkin_replied", brand_id=brand_id, brand_name=brand_name, kind="kit_view")},
        ]
    else:
        cat = (category or "").strip().lower()
        if cat and cat not in ("other", "unknown", "n/a"):
            who = f"{'An' if cat[0] in 'aeiou' else 'A'} {cat} brand"
        else:
            who = "A brand"
        subject = f"{who} just opened your kit"
        headline = f"{who} opened your kit"
        lines = [
            f"{escape(who)} opened your Newcollab kit just now.",
            "Open Polly to see who it was and send a short follow-up while you're top of mind. "
            "Follow-ups never use a free pitch.",
        ]
        buttons = [
            {"label": "See who & follow up", "href": chip_link("draft_followup", brand_id=brand_id, kind="kit_view")},
        ]
        lines.append("On Pro the brand's name shows right here, and I send up to 20 brand pitches daily for you.")
    links = None if is_pro else [{"label": "See what Pro does ($19/mo)", "href": upgrade_link("kit_view_pro")}]
    return {
        "subject": subject,
        "html": render_email(first_name, headline, lines, buttons, unsubscribe_url, links=links),
    }


ONE_TAP_KEYS = ("checkin_24h", "follow_up_d4", "follow_up_d10")


def _one_tap(creator_id: Any, pairs, nudge: Dict[str, Any], brand: str, kind: str) -> List[Dict[str, str]]:
    from services.checkin_links import one_tap_url

    out = []
    for chip_id, label in pairs:
        href = one_tap_url(creator_id, chip_id, nudge.get("task_id"), nudge.get("brand_id"), brand, kind)
        if not href:
            return []
        out.append({"label": label, "href": href})
    return out


def nudge_email(first_name: str, nudge: Dict[str, Any], unsubscribe_url: str = "",
                creator_id: Any = None, is_pro: bool = True) -> Dict[str, str]:
    import re
    from services.checkin_links import CHECKIN_BUTTONS, CHECKIN_LINKS, PR_BUTTONS, REPLY_BUTTONS

    key = nudge.get("key") or "follow_up_d4"
    brand = nudge.get("brand_name") or "that brand"
    subject = NUDGE_SUBJECTS.get(key, "Update on {brand}?").format(brand=brand)
    message = str(nudge.get("message") or "")
    message_html = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", escape(message))
    if creator_id and key == "reply_interested":
        buttons = _one_tap(creator_id, REPLY_BUTTONS, nudge, brand, key)
        if buttons:
            lines = [message_html]
            links = None
            if not is_pro:
                lines.append("On Pro I write the reply with your ad usage rate, so a gifted yes can turn into "
                             "a paid deal.")
                links = [{"label": "Get Pro ($19/mo)", "href": upgrade_link("interested_pro")}]
            return {
                "subject": subject,
                "html": render_email(first_name, subject, lines, buttons, unsubscribe_url, links=links),
            }
    if creator_id and key in ONE_TAP_KEYS + ("pr_shipped",):
        pr = key == "pr_shipped"
        buttons = _one_tap(creator_id, PR_BUTTONS if pr else CHECKIN_BUTTONS, nudge, brand, key)
        links = [] if pr else _one_tap(creator_id, CHECKIN_LINKS, nudge, brand, key)
        if buttons:
            lines = [message_html, "Tap what happened. That's all I need, no login."]
            return {
                "subject": subject,
                "html": render_email(first_name, subject, lines, buttons, unsubscribe_url, links=links),
            }
    buttons = []
    for chip in nudge.get("chips") or []:
        cid = chip.get("id")
        if cid not in EMAIL_CHIP_IDS:
            continue
        buttons.append({
            "label": chip.get("label") or cid,
            "href": chip_link(cid, nudge.get("task_id"), nudge.get("brand_id"), brand, kind=key),
        })
        if len(buttons) >= 3:
            break
    if not buttons:
        buttons = [{"label": "Open Polly", "href": chip_link("checkin_replied", nudge.get("task_id"), nudge.get("brand_id"), brand, kind=key)}]
    lines = [message_html, "One tap and I'll take the next step."]
    links = None
    if key == "reply_needed" and not is_pro:
        lines.append("On Pro I write the reply with your ad usage rate, so a yes can turn into a paid deal.")
        links = [{"label": "Get Pro ($19/mo)", "href": upgrade_link("reply_needed_pro")}]
    return {
        "subject": subject,
        "html": render_email(first_name, subject, lines, buttons, unsubscribe_url, links=links),
    }


def _recipient(conn, creator_id: int, kind: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Who to email, or None. With ``kind`` the email rulebook (services.email_policy) decides too."""
    cur = _cursor(conn)
    cur.execute(
        """
        SELECT c.id AS creator_id, u.id AS user_id, u.email, u.first_name,
               c.subscription_tier, c.unlocks_tier, u.unsubscribed_at,
               c.approval_status
        FROM creators c JOIN users u ON u.id = c.user_id
        WHERE c.id = %s
        """,
        (creator_id,),
    )
    row = cur.fetchone()
    if not row or not row.get("email") or row.get("unsubscribed_at"):
        return None
    if row.get("approval_status") in WAITLISTED_STATUSES:
        return None
    row = dict(row)
    row["is_pro"] = (
        (row.get("unlocks_tier") or "") == "pro"
        or (row.get("subscription_tier") or "").lower() == "pro"
    )
    first = (row.get("first_name") or "").strip()
    row["first"] = first.split()[0].capitalize() if first else ""
    if kind:
        from services.email_policy import allowed

        if not allowed(conn, creator_id, kind, row["is_pro"]):
            return None
    return row


def _recently_emailed(conn, creator_id: int, kinds: List[str], within: timedelta) -> bool:
    cur = _cursor(conn)
    cur.execute(
        """
        SELECT 1 FROM polly_email_log
        WHERE creator_id = %s AND kind = ANY(%s) AND ok AND sent_at > %s
        LIMIT 1
        """,
        (creator_id, kinds, utc_now() - within),
    )
    return cur.fetchone() is not None


def _already_emailed_ref(conn, kind: str, ref_id: Any) -> bool:
    cur = _cursor(conn)
    cur.execute(
        "SELECT 1 FROM polly_email_log WHERE kind = %s AND ref_id = %s AND ok LIMIT 1",
        (kind, ref_id),
    )
    return cur.fetchone() is not None


def _log_email(conn, creator_id, kind, brand_id, ref_id, subject, result) -> None:
    cur = _cursor(conn)
    cur.execute(
        """
        INSERT INTO polly_email_log (creator_id, kind, brand_id, ref_id, subject, message_id, ok, error)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            creator_id, kind, brand_id, ref_id, (subject or "")[:200],
            (result or {}).get("message_id"),
            bool((result or {}).get("success")),
            ((result or {}).get("error") or "")[:300] or None,
        ),
    )
    conn.commit()


def _default_send(to_email: str, subject: str, html: str, unsubscribe_url: str, kind: str) -> Dict[str, Any]:
    from services.resend_mail import send_resend_email

    return send_resend_email(
        to_email, subject, html,
        unsubscribe_url=unsubscribe_url or None,
        tags=[{"name": "type", "value": "polly_alert"}, {"name": "kind", "value": kind}],
    )


def email_kit_views(conn, limit: int = 40, dry_run: bool = False, send_fn: Optional[Callable] = None, test_email: str = "") -> List[Dict[str, Any]]:
    ensure_alert_tables(conn)
    send = send_fn or _default_send
    cur = _cursor(conn)
    cur.execute(
        """
        SELECT e.id, e.creator_id, e.brand_id,
               COALESCE(b.brand_name, e.event_data->>'brand_name') AS brand_name,
               b.category
        FROM polly_timeline_events e
        LEFT JOIN pr_brands b ON b.id = e.brand_id
        WHERE e.event_type = 'portfolio_viewed' AND e.occurred_at > %s
        ORDER BY e.occurred_at DESC
        LIMIT %s
        """,
        (utc_now() - KIT_VIEW_EMAIL_WINDOW, limit * 3),
    )
    out = []
    for row in [dict(r) for r in cur.fetchall()]:
        if len(out) >= limit:
            break
        if _already_emailed_ref(conn, "kit_view", row["id"]):
            continue
        if _recently_emailed(conn, row["creator_id"], ["kit_view"], KIT_VIEW_THROTTLE):
            continue
        who = _recipient(conn, row["creator_id"], kind="kit_view")
        if not who:
            continue
        unsub = _unsubscribe_url(who["user_id"])
        from services.polly_tracker import followup_unlocks_at

        mail = kit_view_email(
            who["first"], row.get("brand_name") or "A brand", row.get("brand_id"),
            who["is_pro"], row.get("category") or "", unsub,
            followup_at=followup_unlocks_at(conn, row["creator_id"], row.get("brand_id"), row.get("brand_name")),
        )
        item = {"creator_id": row["creator_id"], "kind": "kit_view", "subject": mail["subject"], "to": who["email"]}
        if dry_run:
            out.append(item)
            continue
        result = send(test_email or who["email"], mail["subject"], mail["html"], unsub, "kit_view")
        _log_email(conn, row["creator_id"], "kit_view", row.get("brand_id"), row["id"], mail["subject"], result)
        item["ok"] = bool(result.get("success"))
        out.append(item)
    return out


def email_nudges(conn, delivered: List[Dict[str, Any]], dry_run: bool = False, send_fn: Optional[Callable] = None, test_email: str = "") -> List[Dict[str, Any]]:
    """Email the nudges the cron just posted in-thread (one per creator per 20h)."""
    ensure_alert_tables(conn)
    send = send_fn or _default_send
    out = []
    for entry in delivered or []:
        cid = entry.get("creator_id")
        nudge = entry.get("nudge") or {}
        if not cid or not nudge:
            continue
        if _recently_emailed(conn, cid, ["nudge"], NUDGE_EMAIL_THROTTLE):
            continue
        who = _recipient(conn, cid, kind="nudge")
        if not who:
            continue
        unsub = _unsubscribe_url(who["user_id"])
        mail = nudge_email(who["first"], nudge, unsub, creator_id=cid, is_pro=who["is_pro"])
        item = {"creator_id": cid, "kind": "nudge", "subject": mail["subject"], "to": who["email"]}
        if dry_run:
            out.append(item)
            continue
        result = send(test_email or who["email"], mail["subject"], mail["html"], unsub, nudge.get("key") or "nudge")
        _log_email(conn, cid, "nudge", nudge.get("brand_id"), nudge.get("task_id"), mail["subject"], result)
        item["ok"] = bool(result.get("success"))
        out.append(item)
    return out


_INTRO_STAGE = {
    "just_starting": "you're just starting",
    "early_stage": "you've done a few collabs",
    "growing": "you're growing",
    "established": "you're already working with brands",
}
_INTRO_PAIN = {
    "finding_brands": "the hard part is knowing who to pitch",
    "no_replies": "brands aren't replying",
    "writing_pitches": "writing the pitch is the hard part",
    "no_portfolio": "you don't have a kit to send yet",
    "pricing": "you're not sure what to charge",
}


def intro_email(first_name: str, survey: Optional[Dict[str, Any]] = None, unsubscribe_url: str = "") -> Dict[str, str]:
    """One-time nudge for creators who signed up but never opened Polly."""
    survey = survey if isinstance(survey, dict) else {}
    told = [
        _INTRO_STAGE.get(str(survey.get("segment") or "")),
        next((_INTRO_PAIN[p] for p in (survey.get("pain") or []) if p in _INTRO_PAIN), None),
    ]
    told = [t for t in told if t]
    subject = "I picked 3 gifted brands for you"
    lines = []
    if told:
        lines.append(f"You told us {' and '.join(told)}. So I did that bit.")
    lines.append(
        "I've lined up 3 brands that are picking creators your size right now. "
        "Tap <strong>Contact</strong> on one and I'll write the pitch for you. It takes two minutes."
    )
    params = urlencode({"utm_source": "email", "utm_medium": "polly_alert", "utm_campaign": "polly_intro"})
    buttons = [{"label": "See my 3 brands", "href": f"{frontend_url()}{POLLY_PATH}?{params}"}]
    return {
        "subject": subject,
        "html": render_email(first_name, "Your first 3 brands are ready", lines, buttons, unsubscribe_url),
    }


def email_never_opened(conn, limit: int = 25, dry_run: bool = False, send_fn: Optional[Callable] = None, test_email: str = "") -> List[Dict[str, Any]]:
    ensure_alert_tables(conn)
    from services.polly_usage import _cursor as usage_cursor

    usage_cursor(conn)
    conn.commit()
    send = send_fn or _default_send
    cur = _cursor(conn)
    now = utc_now()
    cur.execute(
        f"""
        SELECT c.id AS creator_id, c.onboarding_survey
        FROM creators c
        WHERE c.created_at < %s AND c.created_at > %s
          AND COALESCE(c.onboarding_survey->>'segment', '') <> 'is_brand'
          AND {WAITLIST_EXCLUDE_SQL}
          AND NOT EXISTS (
              SELECT 1 FROM polly_usage_events e WHERE e.creator_id = c.id AND e.event = 'open'
          )
          AND NOT EXISTS (
              SELECT 1 FROM polly_email_log l WHERE l.creator_id = c.id AND l.kind = 'polly_intro'
          )
        ORDER BY c.created_at DESC
        LIMIT %s
        """,
        (now - INTRO_EMAIL_AFTER, now - INTRO_EMAIL_WINDOW, limit),
    )
    out = []
    for row in [dict(r) for r in cur.fetchall()]:
        who = _recipient(conn, row["creator_id"], kind="polly_intro")
        if not who:
            continue
        survey = row.get("onboarding_survey")
        if isinstance(survey, str):
            try:
                import json
                survey = json.loads(survey)
            except Exception:
                survey = {}
        unsub = _unsubscribe_url(who["user_id"])
        mail = intro_email(who["first"], survey, unsub)
        item = {"creator_id": row["creator_id"], "kind": "polly_intro", "subject": mail["subject"], "to": who["email"]}
        if dry_run:
            out.append(item)
            continue
        result = send(test_email or who["email"], mail["subject"], mail["html"], unsub, "polly_intro")
        _log_email(conn, row["creator_id"], "polly_intro", None, None, mail["subject"], result)
        item["ok"] = bool(result.get("success"))
        out.append(item)
    return out


BRIEF_MAX_PER_BATCH = 2  # reminders about the same written pitches, then stop


def month_progress_line(month: Optional[Dict[str, Any]]) -> str:
    """'5 of 8 pitches sent' under the goal; past it, celebrate instead of printing '17 of 8'."""
    month = month or {}
    sent, goal = int(month.get("pitches") or 0), int(month.get("pitches_goal") or 0)
    if not goal:
        return ""
    if sent >= goal:
        return f"<strong>{sent}</strong> pitches sent this month. You're past your goal, keep it rolling."
    return f"This month: <strong>{sent} of {goal}</strong> pitches sent."


def brief_brand_facts(conn, brand_ids: List[Any]) -> Dict[int, Dict[str, Any]]:
    """Logo, PR box value and how many creators the brand gifted lately (TikTok scan), for the brief's cards."""
    ids = [int(b) for b in brand_ids if b]
    if not ids:
        return {}
    cur = _cursor(conn)
    try:
        cur.execute("""
            SELECT b.id, b.logo_url, b.avg_product_value, b.category,
                   (SELECT COUNT(DISTINCT v.creator_handle)
                    FROM discovered_brands d
                    JOIN brand_signals s ON s.discovered_brand_id = d.id AND s.signal_type IN ('gifted', 'paid')
                    JOIN tiktok_videos v ON v.tiktok_id = s.tiktok_id
                    WHERE d.brand_id = b.id AND v.created_at > NOW() - INTERVAL '30 days') AS creators_30d
            FROM pr_brands b WHERE b.id = ANY(%s)""", (ids,))
        return {int(r["id"]): dict(r) for r in cur.fetchall()}
    except Exception as err:
        conn.rollback()
        print(f"[Polly alerts] brief facts skipped: {err}")
        return {}


def _brief_card(name: str, facts: Dict[str, Any], href: str, label: str = "Send it") -> str:
    logo = (facts or {}).get("logo_url")
    initials = "".join(w[0] for w in name.split()[:2]).upper() or "?"
    mark = (f'<img src="{escape(logo, quote=True)}" width="44" height="44" alt="" '
            f'style="display:block;width:44px;height:44px;border-radius:12px;object-fit:contain;background:#fff;'
            f'border:1px solid #EEECE6;">' if logo else
            f'<div style="width:44px;height:44px;border-radius:12px;background:#F1EFE9;color:#111827;'
            f'font-weight:800;font-size:15px;line-height:44px;text-align:center;">{escape(initials)}</div>')
    bits = []
    n = int((facts or {}).get("creators_30d") or 0)
    if n >= 2:
        bits.append(f"Gifted {n} creators this month")
    try:
        value = int(float((facts or {}).get("avg_product_value") or 0))
    except (TypeError, ValueError):
        value = 0
    if value > 0:
        bits.append(f"PR box ~${value}")
    if not bits and (facts or {}).get("category"):
        bits.append(str(facts["category"]).capitalize())
    sub = escape(" · ".join(bits))
    return (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        'style="border:1px solid #E7E4DC;border-radius:14px;margin:0 0 10px 0;"><tr>'
        f'<td width="56" style="padding:12px 0 12px 12px;vertical-align:middle;">{mark}</td>'
        '<td style="padding:12px;vertical-align:middle;font-family:-apple-system,Segoe UI,Helvetica,Arial,sans-serif;">'
        f'<div style="font-size:16px;font-weight:800;color:#111827;">{escape(name)}</div>'
        + (f'<div style="font-size:13px;color:#6B7280;margin-top:2px;">{sub}</div>' if sub else "")
        + '</td><td align="right" style="padding:12px;vertical-align:middle;">'
        f'<a href="{escape(href, quote=True)}" style="display:inline-block;padding:10px 14px;border-radius:999px;'
        'background:#111827;color:#FFFFFF;font-size:13px;font-weight:700;text-decoration:none;white-space:nowrap;">'
        f'{escape(label)}</a></td></tr></table>'
    )


def unsent_brief_email(first_name: str, drafts: List[Dict[str, Any]], career: Optional[Dict[str, Any]] = None,
                       unsubscribe_url: str = "", facts: Optional[Dict[int, Dict[str, Any]]] = None) -> Dict[str, str]:
    """Free creators' pitches that Polly wrote but that never went out: the brands, why they're worth it, one tap
    to send from Gmail, and the Pro line (on Pro, Polly sends them)."""
    facts = facts or {}
    top = drafts[0]
    name = top.get("brand_name") or "that brand"
    top_facts = facts.get(int(top.get("brand_id") or 0)) or {}
    gifted = int(top_facts.get("creators_30d") or 0)
    if gifted >= 2:
        subject = f"{name} is gifting creators like you. Your pitch is ready"
    elif len(drafts) == 1:
        subject = f"Your {name} pitch is ready to send"
    else:
        subject = f"Your {len(drafts)} pitches are ready to send"
    intro = ("I wrote it, it just needs your tap. It goes out from your own Gmail, and I follow up for you."
             if len(drafts) == 1 else
             "I wrote them, they just need your tap. They go out from your own Gmail, and I follow up for you.")
    cards = "".join(
        _brief_card(d.get("brand_name") or "A brand", facts.get(int(d.get("brand_id") or 0)) or {},
                    chip_link("send_draft", brand_id=d.get("brand_id"), brand_name=d.get("brand_name") or "",
                              kind="polly_brief"))
        for d in drafts[:3]
    )
    lines = [intro, cards]
    progress = month_progress_line((career or {}).get("month"))
    if progress:
        lines.append(progress)
    lines.append('<span style="color:#6B7280;">Rather not do this part? On <strong>Pro ($19/mo)</strong> I send '
                 'every pitch for you: up to 20 brand pitches daily.</span>')
    buttons = [{
        "label": f"Send my {name} pitch" if len(drafts) == 1 else "Send them from my Gmail",
        "href": chip_link("send_draft", brand_id=top.get("brand_id"), brand_name=name, kind="polly_brief"),
    }]
    return {
        "subject": subject,
        "html": render_email(first_name, subject, lines, buttons, unsubscribe_url),
    }


def _briefs_since(conn, creator_id: int, since) -> int:
    if not since:
        return 0
    cur = _cursor(conn)
    cur.execute("SELECT COUNT(*) AS n FROM polly_email_log WHERE creator_id = %s AND kind = 'polly_brief' "
                "AND sent_at >= %s", (creator_id, since))
    row = cur.fetchone()
    return int((row or {}).get("n") or 0)


def email_unsent_briefs(conn, limit: int = 25, dry_run: bool = False, send_fn: Optional[Callable] = None,
                        test_email: str = "") -> List[Dict[str, Any]]:
    """Every other day at most: creators sitting on unsent drafts who haven't opened Polly in a day."""
    from services.polly_manager import career_snapshot, unsent_drafts

    ensure_alert_tables(conn)
    send = send_fn or _default_send
    cur = _cursor(conn)
    now = utc_now()
    cur.execute(
        """
        SELECT DISTINCT d.creator_id
        FROM polly_drafts d
        WHERE d.handoff_at IS NULL AND d.refunded_at IS NULL
          AND d.drafted_at <= %s AND d.drafted_at >= %s
          AND NOT EXISTS (
              SELECT 1 FROM polly_usage_events u
              WHERE u.creator_id = d.creator_id AND u.event = 'open' AND u.created_at > %s
          )
          AND NOT EXISTS (
              SELECT 1 FROM polly_email_log l
              WHERE l.creator_id = d.creator_id AND l.kind = 'polly_brief' AND l.sent_at > %s
          )
        LIMIT %s
        """,
        (now - BRIEF_AFTER_DRAFT, now - timedelta(days=7), now - BRIEF_QUIET_OPEN,
         now - BRIEF_EMAIL_EVERY, limit * 2),
    )
    out = []
    for row in [dict(r) for r in cur.fetchall()]:
        if len(out) >= limit:
            break
        cid = row["creator_id"]
        if _recently_emailed(conn, cid, ["kit_view", "nudge", "month_report"], OTHER_ALERT_GAP):
            continue
        drafts = unsent_drafts(conn, cid)
        if not drafts:
            continue
        who = _recipient(conn, cid, kind="polly_brief")
        if not who:
            continue
        if who["is_pro"]:
            continue  # Pro: Polly / Autopilot sends; never "go send it yourself"
        if _briefs_since(conn, cid, min(d.get("drafted_at") for d in drafts if d.get("drafted_at"))
                         if any(d.get("drafted_at") for d in drafts) else None) >= BRIEF_MAX_PER_BATCH:
            continue
        unsub = _unsubscribe_url(who["user_id"])
        balance = {"limit": 3}
        mail = unsent_brief_email(who["first"], drafts, career_snapshot(conn, cid, None, balance), unsub,
                                  facts=brief_brand_facts(conn, [d.get("brand_id") for d in drafts]))
        item = {"creator_id": cid, "kind": "polly_brief", "subject": mail["subject"], "to": who["email"]}
        if dry_run:
            out.append(item)
            continue
        result = send(test_email or who["email"], mail["subject"], mail["html"], unsub, "polly_brief")
        _log_email(conn, cid, "polly_brief", drafts[0].get("brand_id"), drafts[0].get("draft_id"), mail["subject"], result)
        item["ok"] = bool(result.get("success"))
        out.append(item)
    return out


def month_report_email(first_name: str, last: Dict[str, int], career: Dict[str, Any], is_pro: bool,
                       matched_left: int = 0, month_label: str = "", unsubscribe_url: str = "") -> Dict[str, str]:
    import re
    from services.polly_manager import month_report_lines

    m = career.get("month") or {}
    cap = None if is_pro else (m.get("pitches_goal") or 3)
    report = month_report_lines(last, is_pro, cap=cap, matched_left=matched_left)
    subject = f"Your {month_label or 'monthly'} report card from Polly"
    lines = [re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", escape(line)) for line in report]
    lines.append(
        f"You're at <strong>{escape(career.get('stage_label') or '')}</strong>. "
        f"This month's goal: {int(m.get('pitches_goal') or 0)} pitches sent."
    )
    nxt = career.get("next") or {}
    if nxt.get("label"):
        lines.append(f"Next step: {escape(nxt['label'])}. {escape(nxt.get('why') or '')}")
    params = urlencode({"utm_source": "email", "utm_medium": "polly_alert", "utm_campaign": "month_report"})
    buttons = [{"label": "See this month's plan", "href": f"{frontend_url()}{POLLY_PATH}?{params}"}]
    return {
        "subject": subject,
        "html": render_email(first_name, subject, lines, buttons, unsubscribe_url),
    }


def email_month_reports(conn, limit: int = 40, dry_run: bool = False, send_fn: Optional[Callable] = None,
                        test_email: str = "", now: Optional[datetime] = None) -> List[Dict[str, Any]]:
    """Days 1-3 of the month: one report card per creator who did anything last month."""
    from services.polly_manager import career_snapshot, load_last_month
    from services.polly_memory import load_thread

    now = now or utc_now()
    if now.day not in MONTH_REPORT_DAYS:
        return []
    ensure_alert_tables(conn)
    send = send_fn or _default_send
    month_ref = int(now.strftime("%Y%m"))
    last_month_label = (now.replace(day=1) - timedelta(days=1)).strftime("%B")
    cur = _cursor(conn)
    cur.execute(
        """
        SELECT DISTINCT e.creator_id
        FROM polly_timeline_events e
        WHERE e.event_type IN ('pitch_sent', 'portfolio_viewed', 'brand_replied_interested',
                               'brand_replied_question', 'content_posted', 'milestone')
          AND e.occurred_at >= date_trunc('month', NOW()) - INTERVAL '1 month'
          AND e.occurred_at < date_trunc('month', NOW())
          AND NOT EXISTS (
              SELECT 1 FROM polly_email_log l
              WHERE l.creator_id = e.creator_id AND l.kind = 'month_report' AND l.ref_id = %s
          )
        LIMIT %s
        """,
        (month_ref, limit),
    )
    out = []
    for row in [dict(r) for r in cur.fetchall()]:
        cid = row["creator_id"]
        who = _recipient(conn, cid, kind="month_report")
        if not who or who["is_pro"]:
            continue
        last = load_last_month(conn, cid)
        if not any(last.values()):
            continue
        thread = load_thread(conn, cid)
        balance = {"is_unlimited": True} if who["is_pro"] else {"limit": 3}
        career = career_snapshot(conn, cid, thread.get("notes") or {}, balance)
        if not career:
            continue
        unsub = _unsubscribe_url(who["user_id"])
        mail = month_report_email(
            who["first"], last, career, who["is_pro"],
            matched_left=len(thread.get("suggested_brands") or []),
            month_label=last_month_label, unsubscribe_url=unsub,
        )
        item = {"creator_id": cid, "kind": "month_report", "subject": mail["subject"], "to": who["email"]}
        if dry_run:
            out.append(item)
            continue
        result = send(test_email or who["email"], mail["subject"], mail["html"], unsub, "month_report")
        _log_email(conn, cid, "month_report", None, month_ref, mail["subject"], result)
        item["ok"] = bool(result.get("success"))
        out.append(item)
    return out


def paywall_followup_email(first_name: str, moment: str, brand_name: str = "",
                           unsubscribe_url: str = "") -> Dict[str, str]:
    """The paywall showed up and they left. One email, tied to what they were doing."""
    brand = (brand_name or "").strip()
    b = escape(brand)
    if moment == "credits_out":
        subject = "I've got more brands lined up for you"
        lines = ["You used your 3 free pitches this month, so I stopped. I still have matched brands waiting."]
        label = "Keep Polly pitching"
    elif moment == "pitch" and brand:
        subject = f"Your {brand} pitch is one tap away"
        lines = [f"You went to pitch <strong>{b}</strong> and hit the free limit. The pitch is ready when you are."]
        label = f"Pitch {brand}"
    elif moment == "after_send":
        subject = "Nice pitch. Want me to send the next one?"
        nxt = f" <strong>{b}</strong> is next on my list." if brand else ""
        lines = [f"Your pitch is out. That's the step most creators never take.{nxt}"]
        label = "Send the next pitch"
    elif moment == "paid_reply" and brand:
        subject = f"Don't let {brand} become a free box"
        lines = [
            f"When <strong>{b}</strong> says yes, the reply decides if it's a free box or a paid deal. "
            "On Pro I write it with your ad usage rate."
        ]
        label = f"Write my {brand} reply"
    else:
        subject = "Want me to run your outreach?"
        lines = ["You had a look at Pro earlier. Here's what it actually does."]
        label = "Put Polly on autopilot"
    lines += [PRO_LINE, "Cancel anytime. Your free pitches still come back next month if you'd rather wait."]
    buttons = [{"label": label, "href": upgrade_link(f"paywall_{moment or 'other'}")}]
    return {
        "subject": subject,
        "html": render_email(first_name, subject, lines, buttons, unsubscribe_url),
    }


def email_paywall_followups(conn, limit: int = 25, dry_run: bool = False, send_fn: Optional[Callable] = None,
                            test_email: str = "") -> List[Dict[str, Any]]:
    """Free creators who saw the paywall 2–48h ago and didn't buy. Once per 30 days."""
    ensure_alert_tables(conn)
    send = send_fn or _default_send
    cur = _cursor(conn)
    now = utc_now()
    cur.execute(
        """
        SELECT DISTINCT ON (e.creator_id)
               e.creator_id, e.meta->>'moment' AS moment,
               NULLIF(e.meta->>'brand_id', '') AS brand_id, b.brand_name
        FROM polly_usage_events e
        LEFT JOIN pr_brands b ON b.id::text = e.meta->>'brand_id'
        WHERE e.event = 'paywall_shown' AND e.creator_id IS NOT NULL
          AND e.created_at > %(window)s AND e.created_at < %(after)s
          AND NOT EXISTS (SELECT 1 FROM polly_usage_events x
                          WHERE x.creator_id = e.creator_id AND x.event = 'paywall_shown'
                            AND x.created_at >= %(after)s)
          AND NOT EXISTS (SELECT 1 FROM polly_usage_events x
                          WHERE x.creator_id = e.creator_id AND x.event = 'checkout_completed'
                            AND x.created_at > e.created_at)
          AND NOT EXISTS (SELECT 1 FROM polly_email_log l
                          WHERE l.creator_id = e.creator_id AND l.ok AND (
                              (l.kind = 'paywall_followup' AND l.sent_at > %(every)s)
                              OR (l.kind = 'checkout_recovery' AND l.sent_at > %(recovery)s)
                              OR l.sent_at > %(gap)s))
          AND NOT EXISTS (SELECT 1 FROM lifecycle_email_sends s
                          WHERE s.creator_id = e.creator_id AND (
                              (s.template_slug = 'max_quota_hit' AND s.status = 'sent' AND s.sent_at > %(quota)s)
                              OR (s.template_slug = 'max_quota_hit' AND e.meta->>'moment' = 'credits_out'
                                  AND s.sent_at >= date_trunc('month', NOW()))
                              OR (s.template_slug = 'max_quota_hit' AND s.status = 'holdout' AND s.sent_at > %(every)s)
                              OR (s.status = 'sent' AND s.sent_at > %(gap)s)))
        ORDER BY e.creator_id, e.created_at DESC
        LIMIT %(limit)s
        """,
        {
            "window": now - PAYWALL_FOLLOWUP_WINDOW,
            "after": now - PAYWALL_FOLLOWUP_AFTER,
            "every": now - PAYWALL_FOLLOWUP_EVERY,
            "recovery": now - CHECKOUT_RECOVERY_OVERLAP,
            "gap": now - OTHER_ALERT_GAP,
            "quota": now - QUOTA_EMAIL_OVERLAP,
            "limit": limit,
        },
    )
    out = []
    for row in [dict(r) for r in cur.fetchall()]:
        cid = row["creator_id"]
        who = _recipient(conn, cid, kind="paywall_followup")
        if not who or who["is_pro"]:
            continue
        unsub = _unsubscribe_url(who["user_id"])
        moment = row.get("moment") or ""
        mail = paywall_followup_email(who["first"], moment, row.get("brand_name") or "", unsub)
        item = {"creator_id": cid, "kind": "paywall_followup", "moment": moment,
                "subject": mail["subject"], "to": who["email"]}
        if dry_run:
            out.append(item)
            continue
        brand_id = row.get("brand_id")
        result = send(test_email or who["email"], mail["subject"], mail["html"], unsub, "paywall_followup")
        _log_email(conn, cid, "paywall_followup", int(brand_id) if str(brand_id or "").isdigit() else None,
                   None, mail["subject"], result)
        item["ok"] = bool(result.get("success"))
        out.append(item)
    return out


def email_weekly_digests(conn, dry_run: bool = False, send_fn: Optional[Callable] = None, test_email: str = "",
                         now: Optional[datetime] = None, limit: int = 25) -> List[Dict[str, Any]]:
    """Monday picks for free creators, in batches across the day (the lifecycle digest)."""
    if (now or utc_now()).weekday() != 0 or send_fn or test_email:
        return []
    from lifecycle_email_engine import process_weekly_digest

    stats = process_weekly_digest(batch_size=limit, limit=limit, dry_run=dry_run, skip_day_check=True)
    sent = int(stats.get("sent") or 0)
    return [{"kind": "weekly_digest", "sent": sent}] if sent else []


def run_alerts(conn, dry_run: bool = False, limit: int = 40, test_email: str = "", send_fn: Optional[Callable] = None) -> Dict[str, Any]:
    """Cron entry: Autopilot sends and the daily line, then event emails (kit views) and the weekly report.

    Per-brand nudges ("quick pulse on X", "day 10, still quiet") no longer post: follow-ups send on
    their own for Pro, and the Monday report lists what's waiting for free creators.
    """
    from services.resend_mail import resend_configured

    can_email = dry_run or bool(send_fn) or resend_configured()
    recycled = 0
    if not dry_run:
        try:
            from services.gig_freshness import pause_stale_paid_gigs

            recycled = pause_stale_paid_gigs(conn)
        except Exception as err:
            print(f"[Polly alerts] gig recycle skipped: {err}")
            try:
                conn.rollback()
            except Exception:
                pass
    gig_contacts: Dict[str, int] = {}
    if not dry_run:
        try:
            from services.gig_contact import enrich_due_gigs

            gig_contacts = enrich_due_gigs(conn)
        except Exception as err:
            print(f"[Polly alerts] gig contact enrichment skipped: {err}")
            try:
                conn.rollback()
            except Exception:
                pass
        try:
            from services.polly_gmail import revoke_idle_free_accounts

            revoke_idle_free_accounts(conn)
        except Exception as err:
            print(f"[Polly alerts] free Gmail cleanup skipped: {err}")
            try:
                conn.rollback()
            except Exception:
                pass
    nudged = 0
    autopilot: Dict[str, Any] = {}
    if not dry_run:
        try:
            from services.polly_autopilot import run_autopilot
            from services.polly_gmail import gmail_configured

            if gmail_configured():
                autopilot = run_autopilot(conn, limit=limit)
        except Exception as err:
            print(f"[Polly alerts] autopilot skipped: {err}")
            try:
                conn.rollback()
            except Exception:
                pass
        try:
            from flask import has_app_context
            from services.polly_gmail import gmail_configured

            if gmail_configured() and has_app_context():
                from routes.polly_autopilot import auto_fill

                autopilot["fill"] = auto_fill(conn)
        except Exception as err:
            print(f"[Polly alerts] autopilot fill skipped: {err}")
            try:
                conn.rollback()
            except Exception:
                pass
        try:
            from services.autopilot_delivery import daily_check

            autopilot["delivery"] = daily_check(conn)
        except Exception as err:
            print(f"[Polly alerts] delivery check skipped: {err}")
            try:
                conn.rollback()
            except Exception:
                pass
        try:
            from services.gifting_radar import finalize_stale

            finalize_stale(conn, limit=1)  # one abandoned TikTok run per pass, kept out of user requests
        except Exception as err:
            print(f"[Polly alerts] radar finalize skipped: {err}")
            try:
                conn.rollback()
            except Exception:
                pass
        try:
            from services.creator_hooks import notify_ready

            autopilot["hooks_ready"] = notify_ready(conn)  # email slow hook scans once they finish
        except Exception as err:
            print(f"[Polly alerts] hooks ready email skipped: {err}")
            try:
                conn.rollback()
            except Exception:
                pass
        try:
            from services.ugc_program import refresh as promote_refresh

            autopilot["promote"] = promote_refresh(conn)  # daily view refresh for Promote Newcollab videos
        except Exception as err:
            print(f"[Polly alerts] promote refresh skipped: {err}")
            try:
                conn.rollback()
            except Exception:
                pass
        try:
            from services.retention_context import run_pauses

            autopilot["pauses"] = run_pauses(conn)  # Pro off when a pause starts, back on when billing restarts
        except Exception as err:
            print(f"[Polly alerts] pause check skipped: {err}")
            try:
                conn.rollback()
            except Exception:
                pass
    emails = []
    if can_email:
        emails += email_kit_views(conn, limit=limit, dry_run=dry_run, send_fn=send_fn, test_email=test_email)
        try:
            emails += email_never_opened(conn, dry_run=dry_run, send_fn=send_fn, test_email=test_email)
        except Exception as err:
            print(f"[Polly alerts] intro emails skipped: {err}")
            try:
                conn.rollback()
            except Exception:
                pass
        from services.autopilot_health import email_autopilot_blocked
        from services.checkout_recovery import email_proof_recovery, email_second_recovery
        from services.founder_wins import email_founder_wins
        from services.new_brand_push import email_new_brand_pushes
        from services.pro_delivery_watch import email_founder_delivery
        from services.pro_manager import email_monday_boards, email_renewal_notes
        from services.pro_trial import email_trial_journey
        from services.free_week_offer import email_free_week_offers
        from services.followup_ready import email_followups_ready
        from services.ugc_roundup import email_ugc_roundups
        from services.moment_emails import (email_first_pitch, email_niche_gifting, email_reply_wins,
                                            email_saved_brands)

        # Order = priority under the one-email-a-day rule (services.email_policy): transactional first, then
        # news (a brand that matches them), then their own work and progress, then the offers. pro_week retired;
        # waitlist sequence off (Nov 6): pending creators are mostly ones we won't approve, so we don't email them.
        for job in (email_trial_journey, email_autopilot_blocked, email_proof_recovery, email_second_recovery, email_renewal_notes,
                    email_founder_wins, email_founder_delivery,
                    email_reply_wins, email_followups_ready, email_new_brand_pushes,
                    email_first_pitch, email_unsent_briefs, email_saved_brands, email_month_reports, email_monday_boards, email_weekly_digests,
                    email_niche_gifting, email_ugc_roundups,
                    email_paywall_followups, email_free_week_offers):
            try:
                emails += job(conn, dry_run=dry_run, send_fn=send_fn, test_email=test_email)
            except Exception as err:
                print(f"[Polly alerts] {job.__name__} skipped: {err}")
                try:
                    conn.rollback()
                except Exception:
                    pass
    return {
        "nudged": nudged,
        "autopilot": autopilot,
        "emails": emails,
        "email_enabled": can_email,
        "recycled_gigs": recycled,
        "gig_contacts": gig_contacts,
    }
