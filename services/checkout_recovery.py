"""Abandoned Pro checkout: short sessions with a Stripe recovery link, an email, and one reminder 3 days later.

Half of all Pro payment attempts fail, mostly declines (insufficient funds, banks blocking subscriptions on
debit or prepaid cards). Most of those creators never retry, so the emails say why it usually fails and
what works (another card, Apple Pay / Google Pay, Link).
"""

from __future__ import annotations

import time
from datetime import timedelta
from typing import Any, Callable, Dict, Optional

from psycopg2.extras import RealDictCursor

SESSION_LIFETIME = timedelta(hours=2)
RECOVERY_EMAIL_EVERY = timedelta(days=7)
KIND = "checkout_recovery"
SECOND_KIND = "checkout_recovery_2"
SECOND_AFTER = timedelta(days=3)
SECOND_UNTIL = timedelta(days=10)
DECLINE_TIP = ("If your card was declined: banks often block subscriptions on debit or prepaid cards. "
               "Another card, Apple Pay, Google Pay or Link usually goes through in a minute.")


def checkout_recovery_kwargs(promo_codes: bool = True, now: Optional[float] = None) -> Dict[str, Any]:
    """No payment_method_types, so Checkout offers every method enabled in Stripe (Link, wallets)."""
    return {
        "expires_at": int((now or time.time()) + SESSION_LIFETIME.total_seconds()),
        "after_expiration": {"recovery": {"enabled": True, "allow_promotion_codes": bool(promo_codes)}},
    }


def recovery_link(session: Dict[str, Any]) -> str:
    rec = ((session or {}).get("after_expiration") or {}).get("recovery") or {}
    return rec.get("url") or ""


def recovery_email(first_name: str, finish_url: str, unsubscribe_url: str = "") -> Dict[str, str]:
    from services.polly_alerts import render_email

    from services.pro_offer import SHORT

    subject = "Your Pro upgrade didn't finish"
    lines = [
        "You started upgrading to Pro, but checkout didn't go through.",
        DECLINE_TIP,
        f"With Pro: {SHORT}, with follow-ups, while you create.",
    ]
    buttons = [{"label": "Finish upgrading", "href": finish_url}]
    return {"subject": subject, "html": render_email(first_name, subject, lines, buttons, unsubscribe_url)}


def handle_expired_session(conn, session: Dict[str, Any], send_fn: Optional[Callable] = None) -> Dict[str, Any]:
    """Email the creator once per week at most, only if they still aren't Pro."""
    from services.polly_alerts import (
        _default_send, _log_email, _recently_emailed, _recipient, _unsubscribe_url,
        ensure_alert_tables,
    )
    from services.subscription_retention import restart_pro_url

    meta = (session or {}).get("metadata") or {}
    if meta.get("tier") != "pro" or not meta.get("creator_id"):
        return {"sent": False, "why": "not_pro_checkout"}
    try:
        creator_id = int(meta["creator_id"])
    except (TypeError, ValueError):
        return {"sent": False, "why": "bad_creator"}
    ensure_alert_tables(conn)
    who = _recipient(conn, creator_id)
    if not who:
        return {"sent": False, "why": "no_recipient"}
    if who["is_pro"]:
        return {"sent": False, "why": "already_pro"}
    if _recently_emailed(conn, creator_id, [KIND], RECOVERY_EMAIL_EVERY):
        return {"sent": False, "why": "throttled"}
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute(
        "SELECT subscription_status FROM creators WHERE id = %s",
        (creator_id,),
    )
    row = cur.fetchone() or {}
    if (row.get("subscription_status") or "") in ("active", "trialing"):
        return {"sent": False, "why": "already_pro"}
    finish = recovery_link(session) or restart_pro_url("checkout_recovery")
    unsub = _unsubscribe_url(who["user_id"])
    mail = recovery_email(who["first"], finish, unsub)
    result = (send_fn or _default_send)(who["email"], mail["subject"], mail["html"], unsub, KIND)
    _log_email(conn, creator_id, KIND, None, None, mail["subject"], result)
    return {"sent": bool((result or {}).get("success")), "why": "sent"}


STEPS = [
    ("&#128269;", "Fresh brands daily", "New brands hiring UGC creators in your niche"),
    ("&#128197;", "Smart pipeline", "The best fits, scheduled across your week"),
    ("&#9993;&#65039;", "Custom pitches, sent for you", "Written for each brand in your voice, sent from your Gmail"),
    ("&#128257;", "A follow-up if they don't reply", "One polite nudge in the same thread"),
    ("&#128202;", "Daily report", "Replies, who opened your portfolio, and new brands"),
]


def lined_up(conn, creator_id: int, matches_fn: Optional[Callable] = None) -> Dict[str, Any]:
    """The brands Polly would pitch first for this creator (the same Thanos picks as their Matches home).
    Never raises: no brands means the email shows the steps only."""
    try:
        if matches_fn is None:
            from services.brand_feed import matches as matches_fn
        data = matches_fn(conn, creator_id, size=12) or {}
        cards = [c for c in (data.get("brands") or []) if (c.get("brand") or {}).get("name")]
        return {"brands": cards[:3], "more": max(0, len(cards) - 3), "has_more": bool(data.get("has_more"))}
    except Exception as err:  # noqa: BLE001
        print(f"[checkout_recovery] lined_up skipped for {creator_id}: {err}")
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        return {"brands": [], "more": 0, "has_more": False}


def _initials(name: str) -> str:
    parts = str(name or "?").split()
    return ((parts[0][:1] if parts else "?") + (parts[1][:1] if len(parts) > 1 else "")).upper()


def _brand_row(card: Dict[str, Any]) -> str:
    from html import escape
    from services.pitch_writer import clean_brand
    b = card.get("brand") or {}
    name = escape(clean_brand(str(b.get("name") or "")))
    logo = str(b.get("logo_url") or "")
    meta = " &middot; ".join(escape(str(x)) for x in [str(b.get("category") or "").title(), b.get("regions")] if x)
    why = escape(str(card.get("why") or card.get("description") or ""))[:140]
    pic = (f'<img src="{escape(logo, quote=True)}" width="40" height="40" alt="" '
           f'style="display:block;width:40px;height:40px;border-radius:10px;object-fit:cover;background:#F3F4F6;">'
           if logo.startswith("https://") else
           f'<div style="width:40px;height:40px;border-radius:10px;background:#F3F4F6;color:#111827;font-weight:700;'
           f'font-size:14px;line-height:40px;text-align:center;">{escape(_initials(b.get("name")))}</div>')
    return (
        '<tr><td style="padding:10px 12px;border:1px solid #E5E7EB;border-radius:12px;background:#FFFFFF;">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>'
        f'<td width="48" valign="top">{pic}</td>'
        '<td valign="top" style="font-family:-apple-system,Segoe UI,Helvetica,Arial,sans-serif;">'
        f'<div style="font-size:15px;font-weight:700;color:#111827;">{name}</div>'
        + (f'<div style="font-size:12px;color:#6B7280;margin-top:1px;">{meta}</div>' if meta else "")
        + (f'<div style="font-size:13px;color:#0B5A47;font-weight:600;margin-top:4px;">&#10024; {why}</div>' if why else "")
        + '</td></tr></table></td></tr><tr><td style="height:8px;line-height:8px;font-size:0;">&nbsp;</td></tr>'
    )


def second_email(first_name: str, finish_url: str, unsubscribe_url: str = "",
                 brands: Optional[list] = None, more: int = 0) -> Dict[str, str]:
    """The reminder 3 days after a checkout that didn't go through: what their assistant would do tomorrow, with the
    brands it already lined up for them (Dec 2026: was three generic lines and the card-decline tip)."""
    from html import escape

    from services.polly_autopilot import DEFAULT_FOLLOWUPS
    from services.pro_offer import DAILY_PITCHES, MAX_DAILY, PRICE

    brands = [b for b in (brands or []) if (b.get("brand") or {}).get("name")][:3]
    from services.pitch_writer import clean_brand
    names = [clean_brand(str(b["brand"]["name"])) for b in brands]
    if len(names) >= 2:
        subject = f"Your pitches to {names[0]} and {names[1]} are ready to go"
    elif names:
        subject = f"Your pitch to {names[0]} is ready to go"
    else:
        subject = "Still want Polly sending your pitches?"
    name = escape((first_name or "").strip() or "there")
    font = "font-family:-apple-system,Segoe UI,Helvetica,Arial,sans-serif;"
    p = f'style="margin:0 0 14px 0;font-size:15px;line-height:1.6;color:#374151;{font}"'

    brand_block = ""
    if brands:
        rows = "".join(_brand_row(b) for b in brands)
        extra = (f'<p style="margin:2px 0 0 0;font-size:13px;color:#6B7280;{font}">+ {more} more brands lined up '
                 f'after these, and new ones every morning.</p>' if more else "")
        brand_block = (
            f'<p style="margin:6px 0 10px 0;font-size:12px;font-weight:700;letter-spacing:.06em;text-transform:uppercase;'
            f'color:#0B5A47;{font}">Lined up for your first run</p>'
            f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0">{rows}</table>{extra}')

    steps = "".join(
        '<tr>'
        f'<td width="38" valign="top" style="padding:0 0 12px 0;"><div style="width:30px;height:30px;border-radius:50%;'
        f'background:#ECFDF3;font-size:15px;line-height:30px;text-align:center;">{icon}</div></td>'
        f'<td valign="top" style="padding:2px 0 12px 0;{font}"><div style="font-size:11px;font-weight:700;color:#0B5A47;'
        f'letter-spacing:.05em;">STEP {i}</div><div style="font-size:14px;font-weight:700;color:#111827;">{title}</div>'
        f'<div style="font-size:13px;color:#6B7280;">{text}</div></td></tr>'
        for i, (icon, title, text) in enumerate(STEPS, 1))
    follow = "one follow-up" if DEFAULT_FOLLOWUPS == 1 else f"{DEFAULT_FOLLOWUPS} follow-ups"
    plan = (f'<p style="margin:4px 0 16px 0;font-size:13px;color:#374151;{font}"><strong>{PRICE}</strong> &middot; '
            f'{DAILY_PITCHES} pitches a weekday to start (up to {MAX_DAILY}, you choose) &middot; {follow} &middot; '
            f'cancel anytime</p>')
    button = (f'<a href="{escape(finish_url, quote=True)}" style="display:inline-block;padding:14px 22px;border-radius:999px;'
              f'background:#0D7A5F;color:#FFFFFF;font-weight:700;font-size:15px;text-decoration:none;{font}">'
              f'Start my assistant</a>')
    tip = (f'<div style="margin:18px 0 0 0;padding:12px 14px;border-radius:12px;background:#F9FAFB;font-size:13px;'
           f'line-height:1.55;color:#4B5563;{font}"><strong>Card declined last time?</strong> Banks often block '
           f'subscriptions on debit or prepaid cards. Another card, Apple Pay, Google Pay or Link usually goes through '
           f'in a minute.</div>')
    unsub = (f'<p style="margin:24px 0 0 0;font-size:12px;color:#9CA3AF;{font}"><a href="{escape(unsubscribe_url, quote=True)}"'
             f' style="color:#9CA3AF;">Unsubscribe</a></p>' if unsubscribe_url else "")
    intro = ("Your Pro checkout didn't go through, so your assistant hasn't started yet. Here's what it does every "
             "weekday morning once it's on" + (", starting with brands I've already picked for you:" if brands else ":"))
    html = (
        '<!doctype html><html><body style="margin:0;padding:0;background:#F7F5F0;">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr><td align="center" style="padding:32px 16px;">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:520px;background:#FFFFFF;border-radius:16px;">'
        f'<tr><td style="padding:28px 28px 22px 28px;{font}">'
        f'<p style="margin:0 0 6px 0;font-size:12px;font-weight:700;letter-spacing:.06em;text-transform:uppercase;color:#0B5A47;">'
        f'&#9679; Your assistant is ready</p>'
        f'<h1 style="margin:0 0 16px 0;font-size:24px;line-height:1.25;color:#111827;">Your outreach, on autopilot.</h1>'
        f'<p {p}>Hey {name},</p><p {p}>{intro}</p>'
        f'{brand_block}'
        f'<div style="margin:18px 0 4px 0;padding:16px 16px 4px 16px;border-radius:14px;background:#F6FBF8;border:1px solid #D7EFE3;">'
        f'<p style="margin:0 0 12px 0;font-size:13px;font-weight:700;color:#111827;{font}">Every weekday morning</p>'
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0">{steps}</table></div>'
        f'<p style="margin:12px 0 4px 0;font-size:14px;color:#374151;{font}">You create. It finds, pitches and follows up. '
        f'You step in when a brand replies.</p>'
        f'{plan}{button}{tip}'
        f'<p style="margin:18px 0 0 0;font-size:13px;color:#6B7280;{font}">— Polly, your Newcollab manager</p>{unsub}'
        '</td></tr></table></td></tr></table></body></html>'
    )
    return {"subject": subject, "html": html}


def email_second_recovery(conn, limit: int = 25, dry_run: bool = False, send_fn: Optional[Callable] = None,
                          test_email: str = "", now=None, matches_fn: Optional[Callable] = None) -> list:
    """Cron: one reminder 3-10 days after the first recovery email, only if they still haven't paid."""
    from datetime import datetime, timezone

    from services.polly_alerts import _default_send, _log_email, _recipient, _unsubscribe_url, ensure_alert_tables
    from services.subscription_retention import restart_pro_url

    now = now or datetime.now(timezone.utc)
    ensure_alert_tables(conn)
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute(
        """
        SELECT l.creator_id, MIN(l.sent_at) AS first_sent FROM polly_email_log l
        WHERE l.kind = %s AND l.ok
        GROUP BY l.creator_id
        HAVING MIN(l.sent_at) BETWEEN %s AND %s
           AND NOT EXISTS (SELECT 1 FROM polly_email_log s WHERE s.creator_id = l.creator_id AND s.kind = %s)
        LIMIT %s
        """,
        (KIND, now - SECOND_UNTIL, now - SECOND_AFTER, SECOND_KIND, limit),
    )
    out = []
    for row in [dict(r) for r in cur.fetchall()]:
        cid = row["creator_id"]
        cur.execute("""SELECT 1 FROM polly_usage_events WHERE creator_id = %s AND event = 'checkout_completed'
                       AND created_at > %s LIMIT 1""", (cid, row["first_sent"]))
        if cur.fetchone():
            continue
        who = _recipient(conn, cid)
        if not who or who["is_pro"]:
            continue
        unsub = _unsubscribe_url(who["user_id"])
        picks = lined_up(conn, cid, matches_fn=matches_fn)
        mail = second_email(who["first"], restart_pro_url(SECOND_KIND), unsub, picks["brands"], picks["more"])
        item = {"creator_id": cid, "kind": SECOND_KIND, "subject": mail["subject"], "to": who["email"]}
        if dry_run:
            out.append(item)
            continue
        result = (send_fn or _default_send)(test_email or who["email"], mail["subject"], mail["html"], unsub, SECOND_KIND)
        _log_email(conn, cid, SECOND_KIND, None, None, mail["subject"], result)
        item["ok"] = bool((result or {}).get("success"))
        out.append(item)
    return out
