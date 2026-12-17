"""What Polly did for a creator, for the "My assistant" page (Dec 2026, replaces the goal-first Tracker top).

Newcollab sells the work it reliably does (sourcing, contact checks, personalised pitches, sending, follow-ups),
not replies it can't control. Every number here is counted from what was actually recorded, never estimated:

- work:     brands lined up, pitches written, contacts checked, pitches sent, follow-ups sent / scheduled,
            portfolio opens. A brand lined up isn't a sent pitch, and a written pitch isn't a sent one.
- workflow: the four jobs Polly runs, each with its real state (running, paused, needs Gmail ...).
- attention: only things the creator must do (connect Gmail, fix a template, update a card ...).
- results:  what brands did after outreach, as logged (replies, gifted, paid). Shown, never promised.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from psycopg2.extras import RealDictCursor

HOLD_TEXT = {
    "greets_creator": "a pitch opens with your own name",
    "greets_other_brand": "your template names a different brand",
    "names_other_brand": "your template mentions a different brand",
    "placeholder": "your template has text that wasn't filled in",
    "wrong_inbox": "the only address found is one brands don't read",
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _week_start(now: datetime) -> datetime:
    day = now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    return day - timedelta(days=day.weekday())


def _cur(conn):
    return conn.cursor(cursor_factory=RealDictCursor)


def _safe(conn, fn, default):
    try:
        return fn()
    except Exception as err:  # noqa: BLE001 -- one missing table must not blank the whole page
        print(f"[assistant_summary] skipped: {err}")
        try:
            conn.rollback()
        except Exception:
            pass
        return default


def _queue_counts(conn, creator_id: int, since: datetime, now: datetime) -> Dict[str, Any]:
    cur = _cur(conn)
    cur.execute(
        """
        SELECT
          COUNT(*) FILTER (WHERE created_at >= %(s)s) AS written,
          COUNT(*) FILTER (WHERE status = 'sent' AND sent_at >= %(s)s) AS sent_checked,
          COUNT(*) FILTER (WHERE status = 'skipped' AND error LIKE 'undeliverable:%%'
                           AND COALESCE(scheduled_for, created_at) >= %(s)s) AS contacts_rejected,
          COUNT(*) FILTER (WHERE status IN ('draft', 'approved')) AS ready,
          MIN(scheduled_for) FILTER (WHERE status = 'approved' AND scheduled_for >= %(n)s) AS next_send,
          COUNT(*) FILTER (WHERE status = 'sent' AND followup_due_at >= %(n)s
                           AND followup_due_at < %(n)s + INTERVAL '7 days'
                           AND followup_status IN ('scheduled', 'headsup')) AS followups_next_7d,
          COUNT(*) FILTER (WHERE error LIKE 'quality:%%' AND COALESCE(scheduled_for, created_at) >= %(n)s - INTERVAL '7 days') AS held,
          MAX(error) FILTER (WHERE error LIKE 'quality:%%' AND COALESCE(scheduled_for, created_at) >= %(n)s - INTERVAL '7 days') AS held_reason,
          COUNT(*) FILTER (WHERE status = 'sent') AS sent_all_time
        FROM polly_autopilot_queue WHERE creator_id = %(c)s
        """,
        {"c": creator_id, "s": since, "n": now},
    )
    return dict(cur.fetchone() or {})


def _lined_up(conn, creator_id: int, now: datetime) -> int:
    cur = _cur(conn)
    cur.execute(
        """SELECT COUNT(DISTINCT brand_id) AS n FROM (
             SELECT brand_id FROM creator_pitch_plan WHERE creator_id = %(c)s AND planned_for >= %(d)s
             UNION SELECT brand_id FROM polly_autopilot_queue WHERE creator_id = %(c)s AND status IN ('draft', 'approved')
           ) x""",
        {"c": creator_id, "d": now.date()},
    )
    return int((cur.fetchone() or {}).get("n") or 0)


def _deals(conn, creator_id: int) -> Dict[str, int]:
    cur = _cur(conn)
    cur.execute(
        """SELECT COUNT(*) FILTER (WHERE deal_type = 'gifted') AS gifted,
                  COUNT(*) FILTER (WHERE deal_type = 'paid') AS paid
           FROM creator_deals WHERE creator_id = %s AND closed_at IS NULL""",
        (creator_id,),
    )
    row = cur.fetchone() or {}
    return {"gifted": int(row.get("gifted") or 0), "paid": int(row.get("paid") or 0)}


def _creator(conn, creator_id: int) -> Dict[str, Any]:
    cur = _cur(conn)
    cur.execute("SELECT subscription_status, approval_status FROM creators WHERE id = %s", (creator_id,))
    return dict(cur.fetchone() or {})


def _fmt_when(at: Optional[datetime], now: datetime) -> str:
    if not at:
        return ""
    at = at if at.tzinfo else at.replace(tzinfo=timezone.utc)
    days = (at.date() - now.date()).days
    if days <= 0:
        return "today"
    if days == 1:
        return "tomorrow"
    return at.strftime("%A")


def summary(conn, creator_id: int, *, is_pro: bool, now: Optional[datetime] = None) -> Dict[str, Any]:
    from services.pro_manager import hours_saved, window_counts

    now = now or _now()
    since = _week_start(now)
    month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    week = _safe(conn, lambda: window_counts(conn, creator_id, since, now), {})
    month_counts = _safe(conn, lambda: window_counts(conn, creator_id, month, now), {})
    q = _safe(conn, lambda: _queue_counts(conn, creator_id, since, now), {})
    lined_up = _safe(conn, lambda: _lined_up(conn, creator_id, now), 0)
    deals = _safe(conn, lambda: _deals(conn, creator_id), {"gifted": 0, "paid": 0})
    creator = _safe(conn, lambda: _creator(conn, creator_id), {})

    from services.polly_autopilot import settings as autopilot_settings
    prefs = _safe(conn, lambda: autopilot_settings(conn, creator_id), {"enabled": True})
    from services.polly_gmail import load_account
    account = _safe(conn, lambda: load_account(conn, creator_id), None)
    from services.pitch_relay import SEND_VIA_NEWCOLLAB, send_via
    via = _safe(conn, lambda: send_via(conn, creator_id), "gmail")
    gmail_ok = bool(account and account.get("connected_at") and not account.get("revoked_at"))
    can_send = gmail_ok or via == SEND_VIA_NEWCOLLAB
    manual = via == "manual"  # sends pitches themselves: no "connect Gmail" / "paused" to-dos
    enabled = bool(prefs.get("enabled", True))
    past_due = str(creator.get("subscription_status") or "") == "past_due"
    running = is_pro and enabled and can_send and not past_due

    pitched = int(week.get("pitched") or 0)
    followups = int(week.get("followups") or 0)
    checked = int(q.get("sent_checked") or 0) + int(q.get("contacts_rejected") or 0)
    work = {
        "lined_up": lined_up,
        "written": int(q.get("written") or 0),
        "contacts_checked": checked,
        "contacts_rejected": int(q.get("contacts_rejected") or 0),
        "sent": pitched,
        "followups_sent": followups,
        "followups_scheduled": int(q.get("followups_next_7d") or 0),
        "kit_views": int(week.get("kit_views") or 0),
        "hours_saved_month": hours_saved(int(month_counts.get("pitched") or 0), int(month_counts.get("followups") or 0)),
        "sent_month": int(month_counts.get("pitched") or 0),
    }

    paused = ("You send" if manual else "Paused") if is_pro and not enabled else None
    next_send = q.get("next_send")
    workflow: List[Dict[str, str]] = [
        {"id": "find", "title": "Finding brands",
         "detail": f"{lined_up} brand{'s' if lined_up != 1 else ''} lined up that fit your niche."
                   if lined_up else "Looking for brands that fit your niche and audience.",
         "state": paused or ("Ongoing" if is_pro else "On Pro")},
        {"id": "contacts", "title": "Checking contacts",
         "detail": (f"{checked} inbox{'es' if checked != 1 else ''} checked this week"
                    + (f", {work['contacts_rejected']} skipped because they'd bounce." if work["contacts_rejected"] else "."))
                   if checked else "Every brand inbox is checked before a pitch goes out, so nothing bounces.",
         "state": paused or ("Ongoing" if is_pro else "On Pro")},
        {"id": "write", "title": "Personalising pitches",
         "detail": f"{work['written']} pitch{'es' if work['written'] != 1 else ''} written this week from your portfolio and each brand."
                   if work["written"] else "Each pitch is written for the brand and its product, from your portfolio.",
         "state": (paused or "Automated") if is_pro else "On Pro"},
        {"id": "send", "title": "Sending and following up",
         "detail": ("You send your pitches yourself from each brand's pitch drawer. Switch to Autopilot any time."
                    if is_pro and manual else
                    "Waiting for your Gmail to be connected." if is_pro and not can_send else
                    (f"Next pitches go out {_fmt_when(next_send, now)}"
                     + (f", {work['followups_scheduled']} follow-up{'s' if work['followups_scheduled'] != 1 else ''} scheduled this week."
                        if work["followups_scheduled"] else ".")) if next_send else
                    "Sends from your Gmail every weekday, with one follow-up in the same thread."),
         "state": ("Manual" if is_pro and manual else "Needs Gmail" if is_pro and not can_send else paused or ("Scheduled" if is_pro else "On Pro"))},
    ]

    attention: List[Dict[str, str]] = []
    if past_due:
        attention.append({"id": "billing", "text": "Your last payment didn't go through, so Polly has paused.",
                          "action": "Update my card", "href": "/creator/dashboard/settings"})
    if is_pro and not can_send and not manual:
        item = {"id": "gmail", "text": "Connect your Gmail so Polly can send your pitches.",
                "action": "Connect Gmail", "href": "/creator/dashboard/matches?polly=1&autopilot=connect"}
        # Dec 2026: no Gmail (or won't connect it)? Polly sends as "you via Newcollab", replies go to their inbox.
        from services.pitch_relay import relay_available
        if _safe(conn, relay_available, False):
            item["text"] = ("Connect your Gmail so Polly can send your pitches, or let her send them as you via "
                            "Newcollab. Brands reply straight to your inbox.")
            item["alt"] = {"id": "relay", "action": "Send without Gmail"}
        attention.append(item)
    if is_pro and not enabled and not manual:
        attention.append({"id": "paused", "text": "You paused Polly. Nothing is going out.",
                          "action": "Resume", "href": "/creator/dashboard/matches?polly=1&autopilot=open"})
    if int(q.get("held") or 0):
        kind = str(q.get("held_reason") or "").split(":", 2)[1:2]
        why = HOLD_TEXT.get(kind[0] if kind else "", "a pitch didn't read right")
        attention.append({"id": "held", "text": f"Polly held {q['held']} pitch{'es' if int(q['held']) != 1 else ''}: {why}.",
                          "action": "Fix my template", "href": "/creator/dashboard/matches?polly=1&autopilot=open"})

    results = {
        "replies": int(week.get("replies") or 0),
        "posted": int(week.get("posted") or 0),
        "gifted_open": deals["gifted"],
        "paid_open": deals["paid"],
    }
    return {
        "running": running,
        "manual": bool(is_pro and manual),
        "is_pro": is_pro,
        "week_start": since.date().isoformat(),
        "work": work,
        "workflow": workflow,
        "attention": attention,
        "results": results,
    }
