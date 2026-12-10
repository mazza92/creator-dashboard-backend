"""Manager surfaces: the Monday weekly report and the note before each renewal.

Sending is daily (one line in Polly per day); reporting is weekly. Every Monday the report leads
with last week's real counts from the send log (pitches, follow-ups, who opened the kit, who
replied) and what's lined up this week. Pro gets it with the week's checklist, in Polly and by
email. Free creators get the same numbers in Polly with the manual next step. A few days before
each renewal, Pro gets a note with the month's totals.
"""

from __future__ import annotations

import re
from calendar import monthrange
from datetime import datetime, timedelta, timezone
from html import escape
from typing import Any, Callable, Dict, List, Optional

from psycopg2.extras import RealDictCursor

WEEKLY_PAID = 2
SWAP_AFTER = timedelta(days=14)
SWAP_WINDOW = timedelta(days=30)
SWAP_MIN_PITCHES = 5
REPLY_LOOKBACK = timedelta(days=30)
POSTED_LOOKBACK = timedelta(days=60)
RENEWAL_NOTE_MIN = timedelta(days=1)
RENEWAL_NOTE_MAX = timedelta(days=6)
NEXT_BRANDS = 5

REPLY_DONE = ("paid_ask_drafted", "pr_shipped", "pr_received", "content_posted", "brand_replied_rejected")
POSTED_DONE = ("ad_usage_asked", "paid_pitch_sent", "milestone")

OPEN_BOARD_CHIP = {"id": "open_board", "label": "Open my weekly report", "action": "board"}
REPLY_EVENTS = ("brand_replied_interested", "brand_replied_question")


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _cursor(conn):
    return conn.cursor(cursor_factory=RealDictCursor)


def _aware(dt: Optional[datetime]) -> Optional[datetime]:
    if not dt:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def week_start(now: Optional[datetime] = None) -> datetime:
    now = _aware(now) or utc_now()
    day = now - timedelta(days=now.weekday())
    return day.replace(hour=0, minute=0, second=0, microsecond=0)


def week_key(now: Optional[datetime] = None) -> str:
    return week_start(now).strftime("%Y-%m-%d")


def _plural(n: int, word: str, many: str = "") -> str:
    return f"{n} {word if n == 1 else (many or word + 's')}"


def _md_html(text: str) -> str:
    return re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", escape(text))


# ---------------------------------------------------------------------------
# Counts
# ---------------------------------------------------------------------------

_WINDOW_SQL = """
    SELECT
      COUNT(DISTINCT brand_id) FILTER (
          WHERE event_type = 'pitch_sent' AND event_label NOT LIKE 'Follow-up%%') AS pitched,
      COUNT(*) FILTER (WHERE event_type = 'pitch_sent' AND event_label LIKE 'Follow-up%%') AS followups,
      COUNT(*) FILTER (WHERE event_type = 'portfolio_viewed') AS kit_views,
      COUNT(DISTINCT brand_id) FILTER (
          WHERE event_type IN ('brand_replied_interested', 'brand_replied_question')) AS replies,
      COUNT(DISTINCT brand_id) FILTER (WHERE event_type = 'content_posted') AS posted,
      COUNT(*) FILTER (WHERE event_type = 'milestone' AND event_label LIKE 'Paid%%') AS paid
    FROM polly_timeline_events
    WHERE creator_id = %s AND occurred_at >= %s AND occurred_at < %s
"""

WINDOW_KEYS = ("pitched", "followups", "kit_views", "replies", "posted", "paid")


def window_counts(conn, creator_id: int, since: datetime, until: Optional[datetime] = None) -> Dict[str, int]:
    cur = _cursor(conn)
    cur.execute(_WINDOW_SQL, (creator_id, since, until or utc_now() + timedelta(minutes=1)))
    row = cur.fetchone() or {}
    return {k: int(row.get(k) or 0) for k in WINDOW_KEYS}


def paid_applications(conn, creator_id: int, since: datetime) -> int:
    cur = _cursor(conn)
    try:
        cur.execute(
            "SELECT COUNT(*) AS n FROM opportunity_applications WHERE creator_id = %s AND applied_at >= %s",
            (creator_id, since),
        )
        return int((cur.fetchone() or {}).get("n") or 0)
    except Exception:
        conn.rollback()
        return 0


def brands_waiting(conn, creator_id: int, event_type: str, done_types, since: datetime,
                   limit: int = 3) -> List[Dict[str, Any]]:
    """Brands with ``event_type`` since ``since`` and no later event in ``done_types``."""
    cur = _cursor(conn)
    cur.execute(
        """
        SELECT * FROM (
            SELECT DISTINCT ON (e.brand_id) e.brand_id, e.event_label, e.occurred_at, b.brand_name
            FROM polly_timeline_events e
            LEFT JOIN pr_brands b ON b.id = e.brand_id
            WHERE e.creator_id = %s AND e.event_type = %s AND e.occurred_at >= %s
              AND e.brand_id IS NOT NULL
              AND NOT EXISTS (
                  SELECT 1 FROM polly_timeline_events d
                  WHERE d.creator_id = e.creator_id AND d.brand_id = e.brand_id
                    AND d.event_type = ANY(%s) AND d.occurred_at >= e.occurred_at
              )
            ORDER BY e.brand_id, e.occurred_at DESC
        ) x ORDER BY occurred_at DESC LIMIT %s
        """,
        (creator_id, event_type, since, list(done_types), int(limit)),
    )
    out = []
    for r in cur.fetchall():
        name = r.get("brand_name") or str(r.get("event_label") or "").split(" · ")[-1].strip()
        out.append({"brand_id": r["brand_id"], "brand_name": name or "this brand"})
    return out


def stalled(conn, creator_id: int, now: Optional[datetime] = None) -> bool:
    """Pitched enough brands at least two weeks ago and heard nothing back since."""
    now = now or utc_now()
    older = window_counts(conn, creator_id, now - SWAP_WINDOW, now - SWAP_AFTER)
    if older["pitched"] < SWAP_MIN_PITCHES:
        return False
    recent = window_counts(conn, creator_id, now - SWAP_WINDOW, now)
    return recent["replies"] == 0


def brand_names(conn, creator_id: int, event_types, since: datetime, until: datetime,
                first_pitch_only: bool = False, limit: int = 5) -> List[str]:
    """Distinct brand names with one of ``event_types`` in the window, most recent first."""
    cur = _cursor(conn)
    cur.execute(
        f"""
        SELECT name FROM (
            SELECT DISTINCT ON (COALESCE(e.brand_id::text, e.event_label))
                   COALESCE(b.brand_name, NULLIF(split_part(e.event_label, ' · ', 2), '')) AS name,
                   e.occurred_at
            FROM polly_timeline_events e
            LEFT JOIN pr_brands b ON b.id = e.brand_id
            WHERE e.creator_id = %s AND e.event_type = ANY(%s) AND e.occurred_at >= %s AND e.occurred_at < %s
              {"AND e.event_label NOT LIKE 'Follow-up%%'" if first_pitch_only else ""}
            ORDER BY COALESCE(e.brand_id::text, e.event_label), e.occurred_at DESC
        ) x WHERE name IS NOT NULL ORDER BY occurred_at DESC LIMIT %s
        """,
        (creator_id, list(event_types), since, until, int(limit)),
    )
    return [r["name"] for r in cur.fetchall()]


def last_week_facts(conn, creator_id: int, now: Optional[datetime] = None) -> Dict[str, Any]:
    """Monday to Sunday before this week, from the timeline (every send is logged there)."""
    end = week_start(now)
    start = end - timedelta(days=7)
    counts = window_counts(conn, creator_id, start, end)
    return {
        **counts,
        "pitched_names": brand_names(conn, creator_id, ("pitch_sent",), start, end, first_pitch_only=True),
        "kit_names": brand_names(conn, creator_id, ("portfolio_viewed",), start, end),
        "reply_names": brand_names(conn, creator_id, REPLY_EVENTS, start, end),
    }


def _named(names: List[str], total: int) -> str:
    shown = ", ".join(f"**{n}**" for n in names[:5])
    more = total - min(len(names), 5)
    return shown + (f" and {more} more" if more > 0 and shown else "")


def report_lines(last: Dict[str, Any], ahead: Dict[str, Any], pro: bool) -> List[str]:
    """Markdown lines for the weekly report. Only real counts; nothing promised about replies."""
    lines: List[str] = []
    pitched, followups = int(last.get("pitched") or 0), int(last.get("followups") or 0)
    sent = (f"✉️ **Last week:** {_plural(pitched, 'pitch', 'pitches')} sent" if pitched or followups
            else "✉️ **Last week:** no pitches went out")
    if pitched and last.get("pitched_names"):
        sent += f" ({_named(last['pitched_names'], pitched)})"
    if followups:
        sent += f" · 🔁 {_plural(followups, 'follow-up')}"
    lines.append(sent + ".")
    if last.get("kit_names"):
        lines.append(f"👀 **Kit opened by:** {_named(last['kit_names'], len(last['kit_names']))}.")
    if last.get("reply_names"):
        lines.append(f"💬 **Replies:** {_named(last['reply_names'], len(last['reply_names']))}. "
                     + ("Your answer is on the list below." if pro else "Ask me and I'll write your answer."))
    if pro:
        lined, per_day = int(ahead.get("lined_up") or 0), int(ahead.get("per_day") or 0)
        if ahead.get("gmail_missing"):
            lines.append("📅 **This week:** nothing can go out until Gmail is connected. It's the first task below.")
        elif lined:
            lines.append(f"📅 **This week:** {_plural(lined, 'brand')} lined up"
                         + (f", {per_day} a day from your Gmail." if per_day else "."))
        else:
            lines.append("📅 **This week:** I'm picking your next brands now"
                         + (f", {per_day} go out each weekday." if per_day else "."))
    else:
        due = ahead.get("followups_due") or []
        if due:
            lines.append(f"🔁 **Follow-ups due:** {_named(due, len(due))}. Ask me and I'll write them.")
        ready = int(ahead.get("ready") or 0)
        if ready:
            lines.append(f"📅 **This week:** {_plural(ready, 'brand')} matched and ready. "
                         "Send them yourself, or let Pro send them from your Gmail every weekday.")
    return lines


# ---------------------------------------------------------------------------
# Monday board (Pro's weekly report + checklist)
# ---------------------------------------------------------------------------

def _task(task_id: str, label: str, detail: str, done: bool, chip: Optional[Dict[str, Any]] = None,
          locked: bool = False, progress: Optional[Dict[str, int]] = None) -> Dict[str, Any]:
    out = {"id": task_id, "label": label, "detail": detail, "done": bool(done), "locked": bool(locked)}
    if chip and not done and not locked:
        out["chip"] = chip
    if progress:
        out["progress"] = progress
    return out


def board_from_facts(facts: Dict[str, Any], now: Optional[datetime] = None) -> Dict[str, Any]:
    """The week as a checklist. Setup first, then the money tasks."""
    now = now or utc_now()
    tasks: List[Dict[str, Any]] = []
    gmail_ready = bool(facts.get("gmail_connected")) or not facts.get("gmail_available", True)
    kit_ready = bool(facts.get("kit_published"))

    if facts.get("gmail_available", True):
        tasks.append(_task(
            "gmail", "Connect Gmail",
            "So I can send your pitches and day-4 follow-ups. Send-only: I can't read your inbox.",
            gmail_ready, {"id": "autopilot", "label": "Connect Gmail", "action": "autopilot"},
        ))
    tasks.append(_task(
        "kit", "Publish your kit",
        "Every pitch links to it, and I can see which brands open it.",
        kit_ready, {"id": "walk_kit", "label": "Finish my kit", "action": "coach_portfolio"},
    ))

    ap = facts.get("autopilot") or {}
    applied = int(facts.get("paid_applied_week") or 0)
    tasks.append(_task(
        "paid_briefs", f"Apply to {WEEKLY_PAID} paid briefs",
        "Brands paying for UGC right now. These pay cash, not product.",
        applied >= WEEKLY_PAID,
        {"id": "paid_ugc", "label": "Show paid briefs", "action": "suggest_gigs", "skip_discovery": True},
        progress={"done": min(applied, WEEKLY_PAID), "total": WEEKLY_PAID},
    ))

    for b in facts.get("replies_open") or []:
        name = b.get("brand_name") or ""
        if not name:
            continue  # a reply with no brand can't be written; never "Reply to this brand"
        tasks.append(_task(
            f"reply_{b.get('brand_id')}", f"Reply to {name}",
            "They said yes. I'll write the reply: your shipping details plus a rate to run the video as an ad.",
            False, {"id": "paid_reply", "label": f"Write my reply to {name}", "action": "paid_reply",
                    "brand_id": b.get("brand_id"), "brand_name": name},
        ))
    for b in facts.get("posted_open") or []:
        name = b.get("brand_name") or "this brand"
        tasks.append(_task(
            f"ad_{b.get('brand_id')}", f"Ask {name} to run your video as an ad",
            "Your post is live. This is the ask that turns a free product into paid usage.",
            False, {"id": "ad_usage", "label": f"Ask {name} about ad usage", "action": "ad_usage",
                    "brand_id": b.get("brand_id"), "brand_name": name},
        ))
    if facts.get("stalled"):
        tasks.append(_task(
            "swap", "Swap in fresh brands",
            "No replies two weeks in. I'll switch to brands that answer creators your size.",
            False, {"id": "line_up", "label": "Swap in new brands", "action": "suggest_brands",
                    "deal": "gifted", "skip_discovery": True},
        ))

    left = [t for t in tasks if not t["done"]]
    week = facts.get("week") or {}
    ahead = {
        "lined_up": int(ap.get("scheduled") or 0) + int(ap.get("drafts") or 0),
        "per_day": int(ap.get("per_day") or 0),
        "gmail_missing": facts.get("gmail_available", True) and not facts.get("gmail_connected"),
    }
    start = week_start(now)
    return {
        "week_of": week_key(now),
        "week_label": f"{start.strftime('%b')} {start.day}",
        "tasks": tasks,
        "left": len(left),
        "report": report_lines(facts.get("last_week") or {}, ahead, pro=True),
        "stats": {
            "pitched": int(week.get("pitched") or 0),
            "followups": int(week.get("followups") or 0),
            "replies": int(week.get("replies") or 0),
            "kit_views": int(week.get("kit_views") or 0),
            "month_sent": int(ap.get("month_sent") or 0),
            "month_target": int(ap.get("monthly_target") or 0),
        },
    }


def load_board_facts(conn, creator_id: int, kit: Optional[Dict[str, Any]] = None,
                     now: Optional[datetime] = None) -> Dict[str, Any]:
    from services.polly_autopilot import (
        batch_size, daily_sends, effective_target, list_items, month_counts, settings,
    )
    from services.polly_gmail import gmail_configured, load_account

    now = now or utc_now()
    start = week_start(now)
    available = gmail_configured()
    account = load_account(conn, creator_id) if available else None
    prefs = settings(conn, creator_id)
    counts = month_counts(conn, creator_id)
    items = list_items(conn, creator_id)
    sent_week = 0
    for item in items:
        if item.get("status") != "sent" or not item.get("sent_at"):
            continue
        sent_at = _aware(datetime.fromisoformat(str(item["sent_at"])))
        if sent_at >= start:
            sent_week += 1
    target = effective_target(prefs.get("monthly_target"))
    return {
        "gmail_available": available,
        "gmail_connected": bool(account and not account.get("revoked_at")),
        "kit_published": bool((kit or {}).get("published")),
        "autopilot": {
            "weekly_target": max(1, -(-target // 4)),
            "sent_week": sent_week,
            "scheduled": counts.get("scheduled", 0),
            "drafts": counts.get("drafts", 0),
            "next_batch": batch_size(counts, target),
            "month_sent": counts.get("sent", 0),
            "monthly_target": target,
            "per_day": daily_sends(conn, creator_id, prefs, now),
        },
        "paid_applied_week": paid_applications(conn, creator_id, start),
        "replies_open": brands_waiting(conn, creator_id, "brand_replied_interested", REPLY_DONE,
                                       now - REPLY_LOOKBACK),
        "posted_open": brands_waiting(conn, creator_id, "content_posted", POSTED_DONE,
                                      now - POSTED_LOOKBACK),
        "stalled": stalled(conn, creator_id, now),
        "week": window_counts(conn, creator_id, start, now + timedelta(minutes=1)),
        "last_week": last_week_facts(conn, creator_id, now),
    }


def load_board(conn, creator_id: int, kit: Optional[Dict[str, Any]] = None,
               now: Optional[datetime] = None) -> Dict[str, Any]:
    return board_from_facts(load_board_facts(conn, creator_id, kit=kit, now=now), now=now)


def board_summary(board: Dict[str, Any], first: str = "") -> str:
    """The chat text above the board card: last week's numbers, then what's left this week."""
    left = int(board.get("left") or 0)
    name = (first or "").strip()
    head = f"Your weekly report{', ' + name if name else ''}, week of {board.get('week_label')}."
    report = "\n\n".join(board.get("report") or [])
    if not left:
        body = "Nothing for you to do this week. I keep sending and following up every weekday."
    else:
        body = f"{_plural(left, 'thing')} for you this week, top to bottom:"
    return "\n\n".join(p for p in [head, report, body] if p)


def board_message(board: Dict[str, Any], first: str = "") -> Dict[str, Any]:
    return {"role": "assistant", "kind": "board", "content": board_summary(board, first), "board": board}


def board_due(notes: Optional[Dict[str, Any]], now: Optional[datetime] = None) -> bool:
    return (notes or {}).get("board_week") != week_key(now)


def upcoming_followups(conn, creator_id: int, now: Optional[datetime] = None, days: int = 7) -> List[Dict[str, Any]]:
    """Autopilot follow-ups going out in the next week (brand id + name), soonest first."""
    now = now or utc_now()
    cur = _cursor(conn)
    try:
        cur.execute(
            """SELECT brand_id, brand_name FROM polly_autopilot_queue
               WHERE creator_id = %s AND followup_status IN ('scheduled', 'headsup')
                 AND followup_due_at BETWEEN %s AND %s
               ORDER BY followup_due_at""",
            (creator_id, now, now + timedelta(days=days)),
        )
        return [dict(r) for r in cur.fetchall() if r.get("brand_name")]
    except Exception:
        conn.rollback()
        return []


def board_email(first_name: str, board: Dict[str, Any], unsubscribe_url: str = "",
                open_href: str = "", followups: Optional[List[Dict[str, Any]]] = None) -> Dict[str, str]:
    from services.polly_alerts import chip_link, render_email

    left = [t for t in board.get("tasks") or [] if not t.get("done")]
    subject = "Your weekly outreach report"
    lines = [_md_html(line) for line in board.get("report") or []]
    followups = followups or []
    if followups:
        # Replaces the per-brand "Tomorrow I follow up with ..." emails: the week's follow-ups in one place.
        names = ", ".join(f"<strong>{escape(f['brand_name'])}</strong>" for f in followups[:6])
        more = len(followups) - 6
        lines.append(f"🔁 This week I follow up with {names}{f' and {more} more' if more > 0 else ''}. "
                     "If one already replied, tap it and I'll hold that follow-up.")
    if left:
        items = "".join(f"<li style=\"margin:0 0 6px 0;\">{escape(t['label'])}</li>" for t in left[:6])
        lines.append(f"For you this week:<ul style=\"margin:8px 0 0 18px;padding:0;\">{items}</ul>")
    lines.append("Every weekday I send new pitches from your Gmail and follow up in the same thread.")
    buttons = [{"label": f"Got a reply from {f['brand_name']}?", "href": chip_link(
        "checkin_replied", brand_id=f.get("brand_id"), brand_name=f["brand_name"], kind="monday_board")}
        for f in followups[:3]]
    if open_href:
        buttons.append({"label": "Open my weekly report", "href": open_href})
    return {"subject": subject, "html": render_email(first_name, subject, lines, buttons, unsubscribe_url)}


# ---------------------------------------------------------------------------
# Renewal note (a few days before each renewal)
# ---------------------------------------------------------------------------

def add_months(dt: datetime, months: int) -> datetime:
    total = dt.month - 1 + months
    year, month = dt.year + total // 12, total % 12 + 1
    return dt.replace(year=year, month=month, day=min(dt.day, monthrange(year, month)[1]))


def next_renewal(started_at: Optional[datetime], ends_at: Optional[datetime],
                 now: Optional[datetime] = None) -> Optional[datetime]:
    """Next billing date: the stored period end, rolled forward a month at a time if stale."""
    now = now or utc_now()
    anchor = _aware(ends_at) or _aware(started_at)
    if not anchor:
        return None
    base, n = anchor, 0
    while add_months(base, n) <= now and n < 120:
        n += 1
    return add_months(base, n)


def renewal_due(renews_at: Optional[datetime], now: Optional[datetime] = None) -> bool:
    now = now or utc_now()
    return bool(renews_at) and now + RENEWAL_NOTE_MIN <= renews_at <= now + RENEWAL_NOTE_MAX


def _date_label(dt: datetime) -> str:
    return f"{dt.strftime('%B')} {dt.day}"


# Minutes a creator spends finding the contact, writing and sending one pitch / one follow-up by hand.
MINUTES_PER_PITCH = 12
MINUTES_PER_FOLLOWUP = 3


def hours_saved(pitched: int, followups: int) -> int:
    return round((pitched * MINUTES_PER_PITCH + followups * MINUTES_PER_FOLLOWUP) / 60)


def renewal_lines(counts: Dict[str, int], renews_at: datetime, next_brands: List[str],
                  gigs: Optional[List[Dict[str, Any]]] = None, kit_names: Optional[List[str]] = None) -> List[str]:
    """Markdown lines: what Pro did this period and what's already queued for the next.

    Written for the member deciding whether to renew: the work done for them in hours, the paid gigs applied
    to, who looked at their kit, and replies asked about (we can't read their inbox, so "no replies" would be
    a guess). Empty when nothing went out: an idle month is fixed earlier, not announced on charge week.
    """
    pitched = int(counts.get("pitched") or 0)
    followups = int(counts.get("followups") or 0)
    views = int(counts.get("kit_views") or 0)
    replies = int(counts.get("replies") or 0)
    gigs = gigs or []
    if not pitched and not gigs:
        return []
    lines = [f"Your Pro month renews on **{_date_label(renews_at)}**. Here's what it did for you:"]
    sent = f"**{_plural(pitched, 'brand')}** pitched"
    if followups:
        sent += f", {_plural(followups, 'follow-up')} sent"
    hours = hours_saved(pitched, followups)
    lines.append(f"📤 {sent}" + (f": about **{hours} hours** of outreach you didn't have to do." if hours >= 2 else "."))
    if gigs:
        named = ", ".join(f"**{g['brand_name']}**" + (f" ({g['pay']})" if g.get("pay") else "") for g in gigs[:4])
        lines.append(f"💰 Applied to **{_plural(len(gigs), 'paid UGC gig')}** for you: {named}.")
    if views:
        who = f": {_named(kit_names or [], views)}" if kit_names else ""
        lines.append(f"👀 **{views}** kit view{'s' if views != 1 else ''} from brands{who}. "
                     "A view means they're considering you.")
    if replies:
        lines.append(f"💬 **{_plural(replies, 'reply', 'replies')}** logged. Tap any yes and I'll write your answer "
                     "and the paid usage ask.")
    else:
        lines.append(
            "💬 I can't see your inbox, so tell me: **did any brand reply?** Tap below and I'll write your answer. "
            "If not yet, that's normal: brands often answer 2–4 weeks after a pitch, and I keep following up."
        )
    if counts.get("paid"):
        lines.append(f"💰 **{_plural(int(counts['paid']), 'paid deal')}** landed.")
    if next_brands:
        listed = ", ".join(f"**{n}**" for n in next_brands[:NEXT_BRANDS])
        lines.append(f"Already lined up for next month: {listed}.")
    return lines


def renewal_note_message(lines: List[str]) -> Dict[str, Any]:
    return {"role": "assistant", "kind": "brief", "content": "\n\n".join(lines),
            "task_chips": [dict(OPEN_BOARD_CHIP)]}


def renewal_email(first_name: str, lines: List[str], unsubscribe_url: str = "", open_href: str = "",
                  manage_href: str = "") -> Dict[str, str]:
    from services.polly_alerts import render_email

    from services.polly_alerts import chip_link

    subject = "What Pro did for you this month"
    html_lines = [_md_html(line) for line in lines]
    buttons = [{"label": "A brand replied", "href": chip_link("a_brand_replied", kind="renewal_note")},
               {"label": "No replies yet: tune my pitches", "href": chip_link("tune_outreach", kind="renewal_note")}]
    if open_href:
        buttons.append({"label": "Open my weekly report", "href": open_href})
    links = [{"label": "Manage plan", "href": manage_href}] if manage_href else None
    return {"subject": subject, "html": render_email(first_name, subject, html_lines, buttons,
                                                     unsubscribe_url, links=links)}


def next_brand_names(conn, creator_id: int, limit: int = NEXT_BRANDS) -> List[str]:
    """Autopilot drafts and scheduled pitches first, then Polly's matched queue."""
    from services.polly import drop_pitched
    from services.polly_autopilot import list_items
    from services.polly_memory import load_thread

    names: List[str] = []
    for item in list_items(conn, creator_id):
        if item.get("status") in ("draft", "approved") and item.get("brand_name"):
            names.append(item["brand_name"])
    thread = load_thread(conn, creator_id)
    for row in drop_pitched(thread.get("suggested_brands") or [], thread.get("notes") or {}):
        if isinstance(row, dict) and row.get("name"):
            names.append(row["name"])
    out: List[str] = []
    for n in names:
        if n.lower() not in {o.lower() for o in out}:
            out.append(n)
    return out[:limit]


def _cancel_scheduled(conn, creator_id: int, since: datetime) -> bool:
    cur = _cursor(conn)
    try:
        cur.execute(
            """
            SELECT 1 FROM creator_retention_events
            WHERE creator_id = %s AND outcome = 'canceled' AND created_at >= %s LIMIT 1
            """,
            (creator_id, since),
        )
        return cur.fetchone() is not None
    except Exception:
        conn.rollback()
        return False


def _post_note(conn, creator_id: int, message: Dict[str, Any], notes_patch: Optional[Dict] = None) -> None:
    from services.polly_memory import load_thread, save_thread

    thread = load_thread(conn, creator_id)
    messages = list(thread.get("messages") or []) + [message]
    notes = dict(thread.get("notes") or {})
    notes.update(notes_patch or {})
    save_thread(conn, creator_id, messages, thread.get("suggested_brands") or [], notes=notes)


def email_renewal_notes(conn, limit: int = 40, dry_run: bool = False, send_fn: Optional[Callable] = None,
                        test_email: str = "", now: Optional[datetime] = None) -> List[Dict[str, Any]]:
    """1-6 days before a Pro renewal: what Pro did this period, posted in Polly and emailed."""
    from services.polly_alerts import (
        _default_send, _log_email, _recipient, _unsubscribe_url, chip_link, ensure_alert_tables, frontend_url,
    )

    now = now or utc_now()
    ensure_alert_tables(conn)
    send = send_fn or _default_send
    cur = _cursor(conn)
    cur.execute(
        """
        SELECT c.id AS creator_id, c.subscription_started_at, c.subscription_ends_at
        FROM creators c
        WHERE LOWER(COALESCE(c.subscription_tier, '')) = 'pro'
          AND c.stripe_subscription_id IS NOT NULL
          AND COALESCE(c.subscription_status, 'active') IN ('active', 'trialing')
        """
    )
    out: List[Dict[str, Any]] = []
    for row in [dict(r) for r in cur.fetchall()]:
        if len(out) >= limit:
            break
        cid = row["creator_id"]
        renews = next_renewal(row.get("subscription_started_at"), row.get("subscription_ends_at"), now)
        if not renewal_due(renews, now):
            continue
        ref = int(renews.strftime("%Y%m%d"))
        cur.execute(
            "SELECT 1 FROM polly_email_log WHERE creator_id = %s AND kind = 'renewal_note' AND ref_id = %s LIMIT 1",
            (cid, ref),
        )
        if cur.fetchone():
            continue
        period_start = add_months(renews, -1)
        if _cancel_scheduled(conn, cid, period_start):
            continue
        who = _recipient(conn, cid)
        if not who:
            continue
        counts = window_counts(conn, cid, period_start, now)
        try:
            from services.gig_autopilot import gigs_applied
            gigs = gigs_applied(conn, cid, period_start)
        except Exception:
            conn.rollback()
            gigs = []
        kit_names = brand_names(conn, cid, ("portfolio_viewed",), period_start, now)
        lines = renewal_lines(counts, renews, next_brand_names(conn, cid), gigs=gigs, kit_names=kit_names)
        if not lines:
            continue
        unsub = _unsubscribe_url(who["user_id"])
        mail = renewal_email(
            who["first"], lines, unsub,
            open_href=chip_link("open_board", kind="renewal_note"),
            manage_href=f"{frontend_url()}/creator/dashboard/settings",
        )
        item = {"creator_id": cid, "kind": "renewal_note", "subject": mail["subject"], "to": who["email"],
                "renews_at": renews.isoformat()}
        if dry_run:
            out.append(item)
            continue
        try:
            _post_note(conn, cid, renewal_note_message(lines))
        except Exception as err:
            print(f"[Pro] renewal thread note skipped: {err}")
            conn.rollback()
        result = send(test_email or who["email"], mail["subject"], mail["html"], unsub, "renewal_note")
        _log_email(conn, cid, "renewal_note", None, ref, mail["subject"], result)
        item["ok"] = bool(result.get("success"))
        out.append(item)
    return out


def email_monday_boards(conn, limit: int = 40, dry_run: bool = False, send_fn: Optional[Callable] = None,
                        test_email: str = "", now: Optional[datetime] = None) -> List[Dict[str, Any]]:
    """Mondays: each Pro creator gets this week's board by email (the board itself lives in Polly)."""
    from services.polly_alerts import (
        _default_send, _log_email, _recipient, _unsubscribe_url, chip_link, ensure_alert_tables,
    )
    from services.polly_kit import load_kit_snapshot

    now = now or utc_now()
    if now.weekday() != 0:
        return []
    ensure_alert_tables(conn)
    send = send_fn or _default_send
    ref = int(week_start(now).strftime("%Y%m%d"))
    cur = _cursor(conn)
    cur.execute(
        """
        SELECT c.id AS creator_id
        FROM creators c
        WHERE (LOWER(COALESCE(c.subscription_tier, '')) = 'pro' OR COALESCE(c.unlocks_tier, '') = 'pro')
          AND NOT EXISTS (
              SELECT 1 FROM polly_email_log l
              WHERE l.creator_id = c.id AND l.kind = 'monday_board' AND l.ref_id = %s
          )
        LIMIT %s
        """,
        (ref, limit),
    )
    out: List[Dict[str, Any]] = []
    for row in [dict(r) for r in cur.fetchall()]:
        cid = row["creator_id"]
        who = _recipient(conn, cid, kind="monday_board")
        if not who:
            continue
        try:
            board = load_board(conn, cid, kit=load_kit_snapshot(conn, cid), now=now)
        except Exception as err:
            print(f"[Pro] board for {cid} skipped: {err}")
            conn.rollback()
            continue
        unsub = _unsubscribe_url(who["user_id"])
        mail = board_email(who["first"], board, unsub, open_href=chip_link("open_board", kind="monday_board"),
                           followups=upcoming_followups(conn, cid, now))
        item = {"creator_id": cid, "kind": "monday_board", "subject": mail["subject"], "to": who["email"]}
        if dry_run:
            out.append(item)
            continue
        result = send(test_email or who["email"], mail["subject"], mail["html"], unsub, "monday_board")
        _log_email(conn, cid, "monday_board", None, ref, mail["subject"], result)
        item["ok"] = bool(result.get("success"))
        out.append(item)
    return out


# ---------------------------------------------------------------------------
# Free creators: the same Monday numbers, with the manual next step
# ---------------------------------------------------------------------------

FREE_REPORT_CHIPS = [
    {"id": "line_up", "label": "Show my matched brands", "action": "suggest_brands", "deal": "gifted",
     "skip_discovery": True},
    {"id": "unlock_pro", "label": "Let Pro send them", "action": "unlock_pro"},
]


def followups_due(conn, creator_id: int, now: Optional[datetime] = None) -> List[str]:
    """Brands whose day-4 follow-up is due and not done (free creators send these themselves)."""
    cur = _cursor(conn)
    try:
        cur.execute(
            """
            SELECT DISTINCT COALESCE(b.brand_name, t.metadata->>'brand_name') AS name
            FROM polly_tasks t LEFT JOIN pr_brands b ON b.id = t.brand_id
            WHERE t.creator_id = %s AND t.type = 'follow_up_due' AND t.status IN ('pending', 'in_progress')
              AND t.due_at <= %s
            """,
            (creator_id, now or utc_now()),
        )
        return [r["name"] for r in cur.fetchall() if r.get("name")][:5]
    except Exception:
        conn.rollback()
        return []


def free_report_message(conn, creator_id: int, thread: Dict[str, Any], first: str = "",
                        now: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
    """None when there's nothing to report (no sends last week, nothing due, no matched brands)."""
    from services.polly import matched_waiting

    last = last_week_facts(conn, creator_id, now)
    ahead = {"followups_due": followups_due(conn, creator_id, now),
             "ready": matched_waiting(thread, limit=3)["count"]}
    # A report needs something that happened (or a follow-up due). "Brands are ready" alone is a nudge the
    # welcome and the Tracker already make, and it made this post every week to creators who did nothing.
    if not (last.get("pitched") or last.get("kit_names") or last.get("reply_names") or ahead["followups_due"]):
        return None
    name = (first or "").strip()
    head = f"Your weekly report{', ' + name if name else ''}, week of {week_label(now)}."
    lines = report_lines(last, ahead, pro=False)
    return {"role": "assistant", "kind": "brief", "content": "\n\n".join([head] + lines),
            "task_chips": [dict(c) for c in FREE_REPORT_CHIPS]}


def week_label(now: Optional[datetime] = None) -> str:
    start = week_start(now)
    return f"{start.strftime('%b')} {start.day}"
