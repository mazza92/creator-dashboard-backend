"""Tell Pro creators when Autopilot can't send: Gmail isn't connected, or Autopilot is paused.

Pro is paid for outreach that happens without the creator watching, so a silent stall reads as
"the app doesn't work" and ends in a cancel. Polly says so in chat and by email, then reminds on
a widening schedule: Gmail every few days until it's fixed (nothing can go out without it), a
pause only a few times (it may be deliberate).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from html import escape
from typing import Any, Callable, Dict, List, Optional, Sequence

from psycopg2.extras import RealDictCursor

GMAIL_KIND = "autopilot_gmail"
PAUSED_KIND = "autopilot_paused"
# Gap before each reminder: the first counts from when sending stopped, the rest from the
# previous reminder. The last gap repeats for Gmail; paused stops after PAUSED_MAX reminders.
# First Gmail reminder 1 hour after Pro starts: new payers who can't connect leave within the first hour.
GMAIL_GAPS = (timedelta(hours=1), timedelta(days=2), timedelta(days=4), timedelta(days=7))
PAUSED_GAPS = (timedelta(days=2), timedelta(days=7), timedelta(days=14))
PAUSED_MAX = len(PAUSED_GAPS)
# Emails follow the gaps above; the chat warning shows at most once a week.
CHAT_NOTE_GAP = timedelta(days=7)
OTHER_KINDS = ["trial_gmail", "trial_ending", "kit_view", "nudge", "polly_brief", "monday_board",
               "renewal_note", "autopilot_week", "paywall_followup", "relay_offer"]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _plural(n: int, word: str) -> str:
    return f"{n} {word if n == 1 else word + ('es' if word.endswith(('ch', 'sh', 's', 'x')) else 's')}"


def record_gmail_failure(conn, creator_id: int, reason: str) -> None:
    """Remember the last failed Gmail connect, so the reminder can say exactly what to do."""
    cur = conn.cursor()
    cur.execute(
        """CREATE TABLE IF NOT EXISTS polly_gmail_failures (
               creator_id INTEGER PRIMARY KEY,
               reason TEXT NOT NULL,
               failed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
               attempts INTEGER NOT NULL DEFAULT 1)"""
    )
    cur.execute(
        """INSERT INTO polly_gmail_failures (creator_id, reason) VALUES (%s, %s)
           ON CONFLICT (creator_id) DO UPDATE SET reason = EXCLUDED.reason, failed_at = NOW(),
               attempts = polly_gmail_failures.attempts + 1""",
        (creator_id, reason),
    )
    conn.commit()


def last_gmail_failure(conn, creator_id: int) -> Optional[str]:
    try:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("SELECT reason FROM polly_gmail_failures WHERE creator_id = %s", (creator_id,))
        row = cur.fetchone()
        return row["reason"] if row else None
    except Exception:
        conn.rollback()
        return None


def _due_after(since: Optional[datetime], warned: Sequence[datetime], gaps: Sequence[timedelta],
               now: datetime, max_count: Optional[int] = None) -> bool:
    since = _aware(since)
    sent = sorted(t for t in (_aware(w) for w in warned) if t and (since is None or t >= since))
    if max_count is not None and len(sent) >= max_count:
        return False
    anchor = sent[-1] if sent else since
    if anchor is None:
        return True
    return now - anchor >= gaps[min(len(sent), len(gaps) - 1)]


def due_kind(row: Dict[str, Any], now: datetime, gmail_available: bool = True) -> Optional[str]:
    """Which warning (if any) is due for this creator right now."""
    # Sending through Newcollab (services.pitch_relay) needs no Gmail: never tell those creators to connect it.
    gmail_missing = (gmail_available and not row.get("gmail") and row.get("subscription_status") != "trialing"
                     and (row.get("send_via") or "gmail") not in ("newcollab", "manual"))
    if gmail_missing:
        since = row.get("revoked_at") or row.get("pro_since")
        if _due_after(since, row.get("gmail_warned") or [], GMAIL_GAPS, now):
            return GMAIL_KIND
        return None
    if not row.get("enabled", True):
        if _due_after(row.get("paused_since"), row.get("paused_warned") or [], PAUSED_GAPS, now, PAUSED_MAX):
            return PAUSED_KIND
    return None


def _date_label(dt: datetime) -> str:
    return f"{dt.strftime('%A, %b')} {dt.day}"


def _waiting_line(waiting: int) -> Optional[str]:
    if not waiting:
        return None
    return (f"<strong>{_plural(waiting, 'pitch')}</strong> {'is' if waiting == 1 else 'are'} "
            "already written and waiting to go out.")


def gmail_email(first_name: str, facts: Dict[str, Any], unsubscribe_url: str = "") -> Dict[str, str]:
    from services.polly_alerts import render_email
    from services.pro_trial import _link

    relay = _relay_first(facts)
    if relay:
        return relay(first_name, facts, unsubscribe_url)
    if facts.get("no_inbox"):
        address = escape(str(facts.get("address") or "the Google account you connected"))
        subject = "Connect a Gmail address so I can send your pitches"
        lead = (f"You connected <strong>{address}</strong>, but that Google account has no Gmail inbox (it was "
                "made with a non-Gmail address), so Google won't let me send from it. Reconnect Autopilot with a "
                "Gmail address, or a Google Workspace work email, and I'll send everything that's waiting.")
    elif facts.get("revoked"):
        subject = "Your Gmail disconnected, so your pitches are on hold"
        lead = ("Your Gmail got disconnected from Newcollab, so I've stopped sending. "
                "I send every pitch and follow-up from your own address, so nothing goes out until it's back.")
    else:
        subject = "I can't send your pitches until Gmail is connected"
        lead = ("You're on Pro, so I can find brands, write your pitches, send them and follow up for you. "
                "But Gmail isn't connected, and I send from your own address, so right now nothing goes out.")
    lines = [lead]
    waiting = _waiting_line(int(facts.get("waiting") or 0))
    if waiting:
        lines.append(waiting)
    if facts.get("failed") in ("gmail_scope", "gmail_denied"):
        lines.append("Last time Google didn't give me permission to send. On the Google screen, tick "
                     "<strong>Send email on your behalf</strong> before you tap Continue (Google leaves it unticked). "
                     "That's the only permission I ask for, and I can't read your inbox.")
    lines.append("It takes 30 seconds. Once it's connected I send on your next send day and follow up on day 4.")
    if not facts.get("enabled", True):
        lines.append("Autopilot is also paused. Switch it back on in the same panel.")
    buttons = [{"label": "Connect Gmail", "href": _link("/creator/dashboard/for-you", GMAIL_KIND,
                                                        {"autopilot": "connect_gmail"})}]
    from services.pro_trial import no_gmail_option
    alt = no_gmail_option(GMAIL_KIND)
    if alt:
        lines.append(alt["line"])
        one_tap = _one_tap(facts, GMAIL_KIND)
        buttons.append({**alt["button"], "href": one_tap} if one_tap else alt["button"])
    return {"subject": subject, "html": render_email(first_name, subject, lines, buttons, unsubscribe_url)}


def _one_tap(facts: Dict[str, Any], campaign: str) -> str:
    """Signed link that switches this creator to Send without Gmail in one tap (no login), or ''."""
    from services.pitch_relay import optin_link
    return optin_link(int(facts["creator_id"]), campaign) if facts.get("creator_id") else ""


def _relay_first(facts: Dict[str, Any]) -> Optional[Callable]:
    """Dec 2026 (Tiffany, iCloud): a creator whose Newcollab email isn't Gmail can't connect it, so the relay is the
    main button for them. Not when they already connected a Google account (revoked / no inbox): that's a fix."""
    from services.pitch_relay import is_gmail_address, relay_available
    email = facts.get("account_email")
    if (not email or is_gmail_address(email) or facts.get("revoked") or facts.get("no_inbox")
            or not relay_available()):
        return None
    return relay_first_email


def relay_first_email(first_name: str, facts: Dict[str, Any], unsubscribe_url: str = "",
                      kind: str = GMAIL_KIND) -> Dict[str, str]:
    from services.polly_alerts import render_email
    from services.pro_trial import _link

    address = escape(str(facts.get("account_email") or "your email"))
    subject = "One tap and your pitches start going out"
    lines = [f"You signed up with <strong>{address}</strong>. That isn't a Gmail inbox, so Google won't let me "
             "send from it, and right now nothing goes out."]
    waiting = _waiting_line(int(facts.get("waiting") or 0))
    if waiting:
        lines.append(waiting)
    lines += [f"Tap below and I send your pitches as <strong>you via Newcollab</strong>. When a brand replies, it "
              f"lands straight in <strong>{address}</strong>. Nothing to connect.",
              "I start on your next send day and follow up on day 4."]
    buttons = [{"label": "Start sending my pitches",
                "href": _one_tap(facts, kind) or _link("/creator/dashboard/for-you", kind, {"autopilot": "no_gmail"})},
               {"label": "I have Gmail, connect it", "href": _link("/creator/dashboard/for-you", kind,
                                                                   {"autopilot": "connect_gmail"})}]
    return {"subject": subject, "html": render_email(first_name, subject, lines, buttons, unsubscribe_url)}


def paused_email(first_name: str, facts: Dict[str, Any], unsubscribe_url: str = "") -> Dict[str, str]:
    from services.polly_alerts import render_email
    from services.pro_trial import _link

    subject = "Autopilot is paused, so no pitches are going out"
    since = _aware(facts.get("paused_since"))
    when = f" since <strong>{escape(_date_label(since))}</strong>" if since else ""
    lines = [f"Autopilot has been paused{when}, so I'm not sending pitches or follow-ups for you."]
    waiting = _waiting_line(int(facts.get("waiting") or 0))
    if waiting:
        lines.append(waiting)
    lines += [
        "Turn it back on and I'll pick up on your next send day. Want different brands instead? "
        "Change your niche and targets in Settings and I'll adjust.",
        "Paused on purpose? No problem, I'll only remind you a couple of times.",
    ]
    buttons = [{"label": "Turn Autopilot back on", "href": _link("/creator/dashboard/for-you", PAUSED_KIND,
                                                                 {"autopilot": "resume"})}]
    return {"subject": subject, "html": render_email(first_name, subject, lines, buttons, unsubscribe_url)}


def chat_note(kind: str, facts: Dict[str, Any]) -> Dict[str, Any]:
    waiting = int(facts.get("waiting") or 0)
    tail = f" {_plural(waiting, 'pitch')} {'is' if waiting == 1 else 'are'} written and waiting." if waiting else ""
    if kind == GMAIL_KIND:
        head = ("⚠️ The Google account you connected has no Gmail inbox, so I can't send from it. "
                "Reconnect with a Gmail address." if facts.get("no_inbox") else
                "⚠️ Your Gmail disconnected, so I've stopped sending." if facts.get("revoked") else
                "⚠️ I can't send your pitches yet: Gmail isn't connected.")
        text = f"{head}{tail} Connect it in **Autopilot** and I'll send on your next send day."
        label = "Connect Gmail"
        if _relay_first(facts):
            email = facts.get("account_email")
            return {"text": (f"⚠️ I can't send your pitches yet: {email} isn't a Gmail inbox, so Google won't let me "
                             f"send from it.{tail} Open **Autopilot** and tap **Send without Gmail**: I send as you "
                             f"via Newcollab and brands reply to {email}."),
                    "chips": [{"id": "autopilot", "label": "Send without Gmail", "action": "autopilot"}]}
        from services.pitch_relay import relay_available
        if relay_available():
            text += " No Gmail? Tap **Send without Gmail** there: I send as you via Newcollab."
    else:
        text = (f"⏸️ Autopilot is paused, so no pitches or follow-ups are going out.{tail} "
                "Turn it back on in **Autopilot** and I'll pick up on your next send day.")
        label = "Turn Autopilot back on"
    return {"text": text, "chips": [{"id": "autopilot", "label": label, "action": "autopilot"}]}


def _candidates(conn, limit: int) -> List[Dict[str, Any]]:
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute(
        """
        SELECT c.id AS creator_id, c.subscription_status,
               (SELECT u.email FROM users u WHERE u.id = c.user_id) AS account_email,
               c.subscription_started_at AS pro_since,
               COALESCE(a.enabled, TRUE) AS enabled, a.send_via,
               CASE WHEN a.enabled IS FALSE THEN a.updated_at END AS paused_since,
               (g.creator_id IS NOT NULL AND g.revoked_at IS NULL) AS gmail,
               g.revoked_at, g.last_error AS gmail_error, g.email AS gmail_address,
               (SELECT COUNT(*) FROM polly_autopilot_queue q
                WHERE q.creator_id = c.id AND q.status IN ('draft', 'approved', 'failed'))::int AS waiting,
               ARRAY(SELECT l.sent_at FROM polly_email_log l
                     WHERE l.creator_id = c.id AND l.ok AND l.kind = %s) AS gmail_warned,
               ARRAY(SELECT l.sent_at FROM polly_email_log l
                     WHERE l.creator_id = c.id AND l.ok AND l.kind = %s) AS paused_warned,
               (SELECT MAX(l.sent_at) FROM polly_email_log l
                WHERE l.creator_id = c.id AND l.ok AND l.kind IN (%s, %s)) AS last_warned
        FROM creators c
        LEFT JOIN polly_autopilot a ON a.creator_id = c.id
        LEFT JOIN polly_gmail_accounts g ON g.creator_id = c.id
        WHERE (c.unlocks_tier = 'pro' OR LOWER(COALESCE(c.subscription_tier, '')) = 'pro')
          AND NOT COALESCE(a.nudges_off, FALSE) AND COALESCE(a.send_via, '') <> 'manual'
          AND (a.enabled IS FALSE
               OR ((g.creator_id IS NULL OR g.revoked_at IS NOT NULL) AND COALESCE(a.send_via, 'gmail') <> 'newcollab'))
        ORDER BY last_warned NULLS FIRST, c.id
        LIMIT %s
        """,
        (GMAIL_KIND, PAUSED_KIND, GMAIL_KIND, PAUSED_KIND, limit),
    )
    return [dict(r) for r in cur.fetchall()]


def email_autopilot_blocked(conn, limit: int = 40, dry_run: bool = False, send_fn: Optional[Callable] = None,
                            test_email: str = "", note_fn: Optional[Callable] = None) -> List[Dict[str, Any]]:
    """Cron: Pro creators whose Autopilot can't send get a Polly chat note and an email."""
    from services.polly_alerts import (
        OTHER_ALERT_GAP, _default_send, _log_email, _recently_emailed, _recipient, _unsubscribe_url,
        ensure_alert_tables,
    )
    from services.polly_autopilot import ensure_autopilot_tables, post_thread_note
    from services.polly_gmail import ensure_gmail_table, gmail_configured
    from services.pro_trial import _billing_recipient

    ensure_alert_tables(conn)
    ensure_autopilot_tables(conn)
    ensure_gmail_table(conn)
    send = send_fn or _default_send

    def note(c, cid, text, chips, kind):
        if note_fn:
            return note_fn(c, cid, text, chips)
        return post_thread_note(c, cid, text, chips, dedupe_key=kind, within=CHAT_NOTE_GAP)

    gmail_available = gmail_configured()
    now = _now()
    out = []
    for row in _candidates(conn, limit):
        cid = row["creator_id"]
        kind = due_kind(row, now, gmail_available)
        if not kind or _recently_emailed(conn, cid, OTHER_KINDS, OTHER_ALERT_GAP):
            continue
        # Service notice about a paid feature that has stopped, so it reaches marketing opt-outs too.
        who = _recipient(conn, cid) or _billing_recipient(conn, cid)
        if not who:
            continue
        facts = {"creator_id": cid, "account_email": row.get("account_email"),
                 "waiting": row.get("waiting"), "enabled": row.get("enabled", True),
                 "revoked": bool(row.get("revoked_at")), "paused_since": row.get("paused_since"),
                 "no_inbox": row.get("gmail_error") == "no_gmail_inbox", "address": row.get("gmail_address"),
                 "failed": last_gmail_failure(conn, cid) if kind == GMAIL_KIND else None}
        unsub = _unsubscribe_url(who["user_id"])
        mail = (gmail_email if kind == GMAIL_KIND else paused_email)(who["first"], facts, unsub)
        item = {"creator_id": cid, "kind": kind, "subject": mail["subject"], "to": who["email"]}
        if dry_run:
            out.append(item)
            continue
        msg = chat_note(kind, facts)
        try:
            note(conn, cid, msg["text"], msg["chips"], kind)
        except Exception as err:
            print(f"[Autopilot health] chat note skipped for {cid}: {err}")
            try:
                conn.rollback()
            except Exception:
                pass
        result = send(test_email or who["email"], mail["subject"], mail["html"], unsub, kind)
        _log_email(conn, cid, kind, None, None, mail["subject"], result)
        item["ok"] = bool(result.get("success"))
        out.append(item)
    return out


# ---------------------------------------------------------------------------
# One-time offer (Dec 2026): every Pro creator who still can't send gets one email with a one-tap switch
# ---------------------------------------------------------------------------

OFFER_KIND = "relay_offer"


def offer_email(first_name: str, facts: Dict[str, Any], unsubscribe_url: str = "") -> Dict[str, str]:
    """Non-Gmail address: the relay-first email. Gmail address: both ways, the one tap first."""
    from services.pitch_relay import is_gmail_address
    from services.polly_alerts import render_email
    from services.pro_trial import _link

    if not is_gmail_address(facts.get("account_email")):
        return relay_first_email(first_name, facts, unsubscribe_url, kind=OFFER_KIND)
    address = escape(str(facts.get("account_email") or "your own inbox"))
    subject = "Your pitches are written. Want me to send them without Gmail?"
    lines = ["You're on Pro, but Gmail isn't connected yet, so Autopilot can't send your pitches."]
    waiting = _waiting_line(int(facts.get("waiting") or 0))
    if waiting:
        lines.append(waiting)
    lines += [f"If connecting Gmail is a hassle, skip it: tap below and I send your pitches as <strong>you via "
              f"Newcollab</strong>. When a brand replies, it lands straight in <strong>{address}</strong>.",
              "Prefer pitches from your own Gmail address? Connect it instead, it takes 30 seconds."]
    buttons = [{"label": "Send without Gmail",
                "href": _one_tap(facts, OFFER_KIND) or _link("/creator/dashboard/for-you", OFFER_KIND,
                                                             {"autopilot": "no_gmail"})},
               {"label": "Connect Gmail", "href": _link("/creator/dashboard/for-you", OFFER_KIND,
                                                        {"autopilot": "connect_gmail"})}]
    return {"subject": subject, "html": render_email(first_name, subject, lines, buttons, unsubscribe_url)}


def offer_candidates(conn) -> List[Dict[str, Any]]:
    """Paying Pro creators (active or trialing) with no way to send who never got the offer."""
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("""
        SELECT c.id AS creator_id, u.email AS account_email,
               (SELECT COUNT(*) FROM polly_autopilot_queue q
                WHERE q.creator_id = c.id AND q.status IN ('draft', 'approved', 'failed'))::int AS waiting
        FROM creators c
        JOIN users u ON u.id = c.user_id
        LEFT JOIN polly_autopilot a ON a.creator_id = c.id
        LEFT JOIN polly_gmail_accounts g ON g.creator_id = c.id AND g.revoked_at IS NULL
        WHERE (c.unlocks_tier = 'pro' OR LOWER(COALESCE(c.subscription_tier, '')) = 'pro')
          AND LOWER(COALESCE(c.subscription_status, '')) IN ('active', 'trialing')
          AND g.creator_id IS NULL AND COALESCE(a.send_via, 'gmail') <> 'newcollab'
          AND NOT COALESCE(a.nudges_off, FALSE)
          AND COALESCE(c.subscription_started_at, NOW() - INTERVAL '30 days') < NOW() - INTERVAL '24 hours'
          AND NOT EXISTS (SELECT 1 FROM polly_email_log l WHERE l.creator_id = c.id AND l.kind = %s AND l.ok)
        ORDER BY c.id""", (OFFER_KIND,))
    return [dict(r) for r in cur.fetchall()]


def email_relay_offers(conn, dry_run: bool = False, send_fn: Optional[Callable] = None, test_email: str = "",
                       limit: int = 20) -> List[Dict[str, Any]]:
    """Cron (Dec 15 2026): a paying creator still without Gmail 24 hours after paying gets the one-tap "Send
    without Gmail" offer, once. Churn feedback: creators who paid and never got going left; 14 paying creators had
    no way to send and the offer had only ever been an admin one-off, never sent."""
    return send_relay_offer(conn, dry_run=dry_run, test_email=test_email, send_fn=send_fn, limit=limit)


def send_relay_offer(conn, dry_run: bool = True, test_email: str = "", send_fn: Optional[Callable] = None,
                     limit: int = 100) -> List[Dict[str, Any]]:
    """Run once by an admin. dry_run lists who would get what; test_email sends every email to one inbox instead
    (and logs nothing, so the real run still goes out)."""
    from services.pitch_relay import is_gmail_address, relay_available
    from services.polly_alerts import _default_send, _log_email, _recipient, _unsubscribe_url, ensure_alert_tables
    from services.pro_trial import _billing_recipient

    if not relay_available():
        return []
    ensure_alert_tables(conn)
    send = send_fn or _default_send
    out = []
    for row in offer_candidates(conn)[:limit]:
        cid = row["creator_id"]
        who = _recipient(conn, cid) or _billing_recipient(conn, cid)
        if not who:
            continue
        facts = {"creator_id": cid, "account_email": row["account_email"], "waiting": row["waiting"]}
        unsub = _unsubscribe_url(who["user_id"])
        mail = offer_email(who["first"], facts, unsub)
        item = {"creator_id": cid, "to": who["email"], "subject": mail["subject"],
                "gmail_address": is_gmail_address(row["account_email"]), "waiting": row["waiting"]}
        if dry_run:
            out.append(item)
            continue
        result = send(test_email or who["email"], mail["subject"], mail["html"], unsub, OFFER_KIND)
        if not test_email:
            _log_email(conn, cid, OFFER_KIND, None, None, mail["subject"], result)
        item["ok"] = bool(result.get("success"))
        out.append(item)
    return out
