"""Abandoned Pro checkout: short sessions with a Stripe recovery link and a three-email sequence (Dec 2026).

1. On expiry (~1h after starting): "Your checkout didn't finish", their lined-up brands, the Stripe resume link.
2. Day 1, proof: real data only (a brand that replied to them or opened their portfolio, creators who started
   this week), the same brands, one button.
3. Day 3, last reminder: the brands again, how recently they worked with creators, and that it's the last email.
No discounts. Every email is short: headline, one line, the brands, one button.

Half of all Pro payment attempts fail, mostly declines (insufficient funds, banks blocking subscriptions on
debit or prepaid cards). Most of those creators never retry, so the emails say why it usually fails and
what works (another card, Apple Pay / Google Pay, Link).
"""

from __future__ import annotations

import time
from datetime import timedelta
from typing import Any, Callable, Dict, Optional

from psycopg2.extras import RealDictCursor

SESSION_LIFETIME = timedelta(hours=1)  # first email ~1h after they left; Stripe minimum is 30 min
RECOVERY_EMAIL_EVERY = timedelta(days=7)
KIND = "checkout_recovery"
SECOND_KIND = "checkout_recovery_2"
SECOND_AFTER = timedelta(days=3)
SECOND_UNTIL = timedelta(days=10)
PROOF_KIND = "checkout_recovery_proof"
PROOF_AFTER = timedelta(hours=20)
PROOF_UNTIL = timedelta(days=2, hours=12)
PROOF_GAP = timedelta(hours=36)  # the day-3 email never lands within 36h of the proof email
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


def recovery_email(first_name: str, finish_url: str, unsubscribe_url: str = "",
                   brands: Optional[list] = None) -> Dict[str, str]:
    """Email 1, right after the checkout expired: nothing was charged, here's what's waiting, resume in one tap."""
    brands = _cards(brands)
    name = (first_name or "").strip()
    headline = ("You're one step from your first pitch" if brands else "Your assistant is one step away")
    lead = f"{name + ', y' if name else 'Y'}our Pro checkout didn't go through, so you weren't charged."
    what = ("These are the brands Polly would pitch first, from your Gmail, starting tomorrow morning." if brands else
            "Polly finds brands for you every morning and pitches them from your Gmail.")
    return _short_email("Your checkout didn't finish", headline, lead, brands, what, "Finish checkout",
                        finish_url, unsubscribe_url)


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
    picks = lined_up(conn, creator_id)
    mail = recovery_email(who["first"], finish, unsub, picks["brands"])
    result = (send_fn or _default_send)(who["email"], mail["subject"], mail["html"], unsub, KIND)
    _log_email(conn, creator_id, KIND, None, None, mail["subject"], result)
    return {"sent": bool((result or {}).get("success")), "why": "sent"}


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
    pic = (f'<img src="{escape(logo, quote=True)}" width="36" height="36" alt="" '
           f'style="display:block;width:36px;height:36px;border-radius:10px;object-fit:cover;background:#F3F4F6;">'
           if logo.startswith("https://") else
           f'<div style="width:36px;height:36px;border-radius:10px;background:#F3F4F6;color:#111827;font-weight:700;'
           f'font-size:13px;line-height:36px;text-align:center;">{escape(_initials(b.get("name")))}</div>')
    return (
        '<tr><td style="padding:8px 10px;border:1px solid #E5E7EB;border-radius:12px;background:#FFFFFF;">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>'
        f'<td width="46" valign="middle">{pic}</td>'
        '<td valign="middle" style="font-family:-apple-system,Segoe UI,Helvetica,Arial,sans-serif;">'
        f'<div style="font-size:15px;font-weight:700;color:#111827;">{name}</div>'
        + (f'<div style="font-size:13px;color:#0B5A47;font-weight:600;margin-top:2px;">{why}</div>' if why else
           (f'<div style="font-size:12px;color:#6B7280;margin-top:2px;">{meta}</div>' if meta else ""))
        + '</td></tr></table></td></tr><tr><td style="height:8px;line-height:8px;font-size:0;">&nbsp;</td></tr>'
    )


def _cards(brands: Optional[list]) -> list:
    return [b for b in (brands or []) if (b.get("brand") or {}).get("name")][:3]


def _names(brands: list) -> list:
    from services.pitch_writer import clean_brand
    return [clean_brand(str(b["brand"]["name"])) for b in brands]


def _short_email(subject: str, headline: str, lead: str, brands: list, what: str, button_label: str,
                 finish_url: str, unsubscribe_url: str = "", note: str = "") -> Dict[str, str]:
    """The one layout all three emails share: headline, one line, up to three brands, one line, one button.
    ``lead``/``what``/``note`` are plain text (escaped here)."""
    from html import escape

    from services.pro_offer import PRICE

    font = "font-family:-apple-system,Segoe UI,Helvetica,Arial,sans-serif;"
    rows = "".join(_brand_row(b) for b in brands)
    brand_block = (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin:4px 0 6px 0;">'
                   f'{rows}</table>' if brands else "")
    note_html = (f'<p style="margin:0 0 16px 0;font-size:14px;line-height:1.5;color:#92400E;background:#FFFBEB;'
                 f'border-radius:10px;padding:10px 12px;">{escape(note, quote=False)}</p>' if note else "")
    button = (f'<a href="{escape(finish_url, quote=True)}" style="display:inline-block;padding:14px 24px;border-radius:999px;'
              f'background:#0D7A5F;color:#FFFFFF;font-weight:700;font-size:15px;text-decoration:none;{font}">'
              f'{escape(button_label, quote=False)}</a>')
    small = (f'<p style="margin:12px 0 0 0;font-size:12px;line-height:1.5;color:#6B7280;{font}">{PRICE}, cancel anytime. '
             f'Card declined? Try Apple Pay, Google Pay or another card.</p>')
    unsub = (f'<p style="margin:18px 0 0 0;font-size:11px;color:#9CA3AF;{font}"><a href="{escape(unsubscribe_url, quote=True)}"'
             f' style="color:#9CA3AF;">Unsubscribe</a></p>' if unsubscribe_url else "")
    html = (
        '<!doctype html><html><body style="margin:0;padding:0;background:#F7F5F0;">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr><td align="center" style="padding:24px 12px;">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:480px;background:#FFFFFF;border-radius:16px;">'
        f'<tr><td style="padding:24px 22px 20px 22px;{font}">'
        f'<h1 style="margin:0 0 6px 0;font-size:22px;line-height:1.25;color:#111827;">{escape(headline, quote=False)}</h1>'
        f'<p style="margin:0 0 14px 0;font-size:15px;line-height:1.5;color:#4B5563;">{escape(lead, quote=False)}</p>'
        f'{brand_block}'
        f'<p style="margin:10px 0 16px 0;font-size:15px;line-height:1.5;color:#111827;">{escape(what, quote=False)}</p>'
        f'{note_html}{button}{small}{unsub}'
        '</td></tr></table></td></tr></table></body></html>'
    )
    return {"subject": subject, "html": html}


def proof(conn, creator_id: int) -> Dict[str, Any]:
    """Real numbers for email 2, never invented: a brand that replied to them (30d) or opened their portfolio (14d),
    and how many creators started Pro / pitches Polly sent in the last 7 days. Never raises."""
    out: Dict[str, Any] = {"replied": None, "viewed": None, "pros_week": 0, "pitches_week": 0}
    try:
        from services.upgrade_reasons import REPLY_EVENTS, _latest_brand
        from services.pitch_writer import clean_brand
        replied = _latest_brand(conn, creator_id, REPLY_EVENTS, 30)
        viewed = None if replied else _latest_brand(conn, creator_id, ("portfolio_viewed",), 14)
        out["replied"] = clean_brand(replied) if replied else None
        out["viewed"] = clean_brand(viewed) if viewed else None
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("""SELECT
            (SELECT COUNT(DISTINCT creator_id) FROM polly_usage_events
              WHERE event = 'checkout_completed' AND created_at > NOW() - INTERVAL '7 days') AS pros,
            (SELECT COUNT(*) FROM polly_autopilot_queue
              WHERE status = 'sent' AND sent_at > NOW() - INTERVAL '7 days') AS pitches""")
        row = cur.fetchone() or {}
        out["pros_week"], out["pitches_week"] = int(row.get("pros") or 0), int(row.get("pitches") or 0)
    except Exception as err:  # noqa: BLE001
        print(f"[checkout_recovery] proof partial for {creator_id}: {err}")
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
    return out


def proof_email(first_name: str, finish_url: str, unsubscribe_url: str = "", brands: Optional[list] = None,
                facts: Optional[Dict[str, Any]] = None) -> Dict[str, str]:
    """Email 2 (day 1): one real proof point, the same brands, one button."""
    brands, facts = _cards(brands), facts or {}
    name = (first_name or "").strip()
    hi = f"{name}, " if name else ""
    pros, pitches = int(facts.get("pros_week") or 0), int(facts.get("pitches_week") or 0)
    crowd = (f"{pros} creators started their assistant this week. Polly sent {pitches:,} pitches for them."
             if pros >= 5 and pitches >= 100 else "")
    if facts.get("replied"):
        b = facts["replied"]
        subject, headline = f"{b} replied to you", f"{b} replied. Imagine that every week"
        lead = f"{hi}that's what one pitch does. Polly sends one to new brands every morning, and follows up."
    elif facts.get("viewed"):
        b = facts["viewed"]
        subject, headline = f"{b} looked at your portfolio", f"{b} opened your portfolio"
        lead = f"{hi}brands are already checking you out. Polly makes sure they hear from you first."
    elif crowd:
        subject, headline, lead = f"{pros} creators started their assistant this week", "Creators are pitching right now", crowd
        crowd = ""
    else:
        subject, headline = "Your pitches are still waiting", "Your pitches are still waiting"
        lead = f"{hi}nothing has gone out yet. Polly is ready when you are."
    what = crowd or ("Polly pitches them from your Gmail, follows up once, and tells you who replies." if brands else
                     "Polly finds brands for you every morning, pitches them from your Gmail, and tells you who replies.")
    return _short_email(subject, headline, lead, brands, what, "Start my assistant", finish_url, unsubscribe_url)


def _freshest_post_days(brands: list):
    """(brand name, days since it last posted with a creator) for the most recent one, or (None, None)."""
    from datetime import datetime

    from services.brand_feed import _age_days
    best = (None, None)
    for card, name in zip(brands, _names(brands)):
        for p in card.get("posts") or []:
            try:
                ts = p.get("posted_at") or p.get("created_at")
                age = int(_age_days(datetime.fromisoformat(str(ts).replace("Z", "+00:00")) if ts else None))
            except Exception:  # noqa: BLE001
                continue
            if 0 <= age <= 30 and (best[1] is None or age < best[1]):
                best = (name, age)
    return best


def second_email(first_name: str, finish_url: str, unsubscribe_url: str = "",
                 brands: Optional[list] = None, more: int = 0) -> Dict[str, str]:
    """Email 3 (day 3), the last reminder. The deadline is real: it's the last email, and the brands are live now
    (how recently one worked with a creator, from their posts). No discount, no fake countdown."""
    brands = _cards(brands)
    names = _names(brands)
    if len(names) >= 2:
        subject = f"Last reminder: your pitches to {names[0]} and {names[1]}"
    elif names:
        subject = f"Last reminder: your pitch to {names[0]}"
    else:
        subject = "Last reminder: still want Polly sending your pitches?"
    name = (first_name or "").strip()
    headline = (f"{len(brands)} brands are waiting for your pitch" if len(brands) > 1 else
                "Your first pitch is ready" if brands else "Your assistant is ready")
    lead = f"{name + ', y' if name else 'Y'}our checkout didn't finish, so nothing has gone out yet."
    what = ("Polly pitches them from your Gmail tomorrow morning, follows up once, and tells you who replies."
            if brands else
            "Polly finds brands for you every morning, pitches them from your Gmail, follows up once, and tells you "
            "who replies.")
    fresh, days = _freshest_post_days(brands)
    when = "today" if days == 0 else "yesterday" if days == 1 else f"{days} days ago"
    note = (f"{fresh} worked with a creator {when}. Brands answer fastest while a campaign is live. "
            "This is the last reminder." if fresh else
            "This is the last reminder. Your picks change as new brands come in.")
    return _short_email(subject, headline, lead, brands, what, "Start my assistant", finish_url, unsubscribe_url,
                        note=note)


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
           AND NOT EXISTS (SELECT 1 FROM polly_email_log p WHERE p.creator_id = l.creator_id AND p.kind = %s
                           AND p.sent_at > %s)
        LIMIT %s
        """,
        (KIND, now - SECOND_UNTIL, now - SECOND_AFTER, SECOND_KIND, PROOF_KIND, now - PROOF_GAP, limit),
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


def email_proof_recovery(conn, limit: int = 25, dry_run: bool = False, send_fn: Optional[Callable] = None,
                         test_email: str = "", now=None, matches_fn: Optional[Callable] = None,
                         proof_fn: Optional[Callable] = None) -> list:
    """Cron: email 2, about a day after the first recovery email, only if they still haven't paid."""
    from datetime import datetime, timezone

    from services.polly_alerts import _default_send, _log_email, _recipient, _unsubscribe_url, ensure_alert_tables
    from services.subscription_retention import restart_pro_url

    now = now or datetime.now(timezone.utc)
    ensure_alert_tables(conn)
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute(
        """
        SELECT l.creator_id, MAX(l.sent_at) AS first_sent FROM polly_email_log l
        WHERE l.kind = %s AND l.ok
        GROUP BY l.creator_id
        HAVING MAX(l.sent_at) BETWEEN %s AND %s
           AND NOT EXISTS (SELECT 1 FROM polly_email_log s WHERE s.creator_id = l.creator_id
                           AND s.kind IN (%s, %s) AND s.sent_at >= MAX(l.sent_at))
        LIMIT %s
        """,
        (KIND, now - PROOF_UNTIL, now - PROOF_AFTER, PROOF_KIND, SECOND_KIND, limit),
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
        mail = proof_email(who["first"], restart_pro_url(PROOF_KIND), unsub, picks["brands"],
                           (proof_fn or proof)(conn, cid))
        item = {"creator_id": cid, "kind": PROOF_KIND, "subject": mail["subject"], "to": who["email"]}
        if dry_run:
            out.append(item)
            continue
        result = (send_fn or _default_send)(test_email or who["email"], mail["subject"], mail["html"], unsub, PROOF_KIND)
        _log_email(conn, cid, PROOF_KIND, None, None, mail["subject"], result)
        item["ok"] = bool((result or {}).get("success"))
        out.append(item)
    return out
