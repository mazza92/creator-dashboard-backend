"""Polly Autopilot (Pro): the cron keeps a week of pitches written and scheduled, sends them from the
creator's Gmail on their send days with no approval step, with up to two follow-ups (day 4, day 10)
in the same thread unless the brand replied."""

from __future__ import annotations
from services.db_ddl import ensure_index, ensure_columns

import random
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional

from psycopg2.extras import RealDictCursor

# 400 a month = 20 personal pitches every weekday (the 'up to 20 a day' plan).
TARGET_OPTIONS = (30, 60, 100, 150, 400)
DEFAULT_MONTHLY_TARGET = 60
# Rows saved before the volume options still hold the old default; they never chose it.
LEGACY_DEFAULT_TARGET = 24
WEEK_BATCH = 15
TARGET_MIN = TARGET_OPTIONS[0]
TARGET_MAX = TARGET_OPTIONS[-1]
MAX_SENDS_PER_DAY = 20
# The volume options that existed before 400 keep their old ceiling, so nobody's sending changes unless they
# pick the 20-a-day plan themselves.
STANDARD_MAX_PER_DAY = 8
STANDARD_TARGET_MAX = 150
# Above this many a day, volume ramps with the Gmail's real sending history (deliverability):
# each day may send at most RAMP_GROWTH x the best day of the last RAMP_LOOKBACK, never less than RAMP_FLOOR.
RAMP_FLOOR = 8
RAMP_GROWTH = 1.5
RAMP_LOOKBACK = timedelta(days=7)
# The browser writes about 20 seconds a pitch, so "start now" writes a few and the cron does the rest.
MANUAL_BATCH = 6
SEND_WINDOW_UTC = (13, 21)
WEEKDAYS = (0, 1, 2, 3, 4)
DEAL_FOCUS = ("auto", "gifted", "paid")
# Dec 2026 churn audit: 52 queued follow-ups after 82 pitches read as spam to a new creator, who cancelled in a
# week. One follow-up by default (creators can still pick 2), and none in a creator's first week on Pro.
DEFAULT_FOLLOWUPS = 1
FIRST_WEEK = timedelta(days=7)
# Gap before each follow-up: day 4 after the pitch, then 6 more days (day 10).
FOLLOWUP_GAPS = (timedelta(days=4), timedelta(days=6))
FOLLOWUP_AFTER = FOLLOWUP_GAPS[0]
HEADSUP_BEFORE = timedelta(days=1)
HEADSUP_MIN_NOTICE = timedelta(hours=20)
NUDGE_HOLD = timedelta(days=5)
# Autopilot needs no approval: any draft left in the queue is scheduled on the next run.
AUTO_APPROVE_AFTER = timedelta(0)
AUTO_FILL_EVERY = timedelta(hours=1)
AUTO_DRAFTS_PER_RUN = 2
FILL_BLOCKED_WAIT = timedelta(hours=5)
# A new Gmail connection sends a little less for its first days (deliverability), and the very first
# pitches go out minutes after connecting instead of waiting for the next send window.
WARMUP_DAYS = timedelta(days=3)
WARMUP_PER_DAY = 2
FIRST_SEND_GAP = timedelta(minutes=10)
# 7-day trial (start choice test, Nov 2026): trialists send on all 7 days. Dec 2026: the free week is a taste, not
# the full plan (it used to ramp to 20 a day, ~100 pitches in the week): 3, 4, then 5 a day, ~32 in the week.
# Their saved plan (up to 20 a day) applies once the trial converts.
TRIAL_RAMP = (3, 4, 5)
TRIAL_MAX_PER_DAY = TRIAL_RAMP[-1]
ALL_DAYS = (0, 1, 2, 3, 4, 5, 6)

REPLIED_EVENTS = ("brand_replied_interested", "brand_replied_question", "brand_replied_rejected")
REPLY_EVENTS = REPLIED_EVENTS + ("dropped", "email_bounced", "pitch_not_sent")

_TABLES_READY = False
_ADDED_COLUMNS = (
    ("polly_autopilot", "deal_focus", "TEXT NOT NULL DEFAULT 'auto'"),
    ("polly_autopilot", "send_days", "TEXT NOT NULL DEFAULT '01234'"),
    ("polly_autopilot", "followups", f"INTEGER NOT NULL DEFAULT {DEFAULT_FOLLOWUPS}"),
    ("polly_autopilot", "filled_at", "TIMESTAMPTZ"),
    ("polly_autopilot", "fill_blocked", "TEXT"),
    ("polly_autopilot", "send_via", "TEXT"),
    # 'goal': follows the creator's monthly $ goal (services.creator_tracker); 'manual': picked by hand, kept.
    ("polly_autopilot", "target_source", "TEXT"),
    # Creator asked never to be reminded to connect a sending inbox (they send pitches themselves). Dec 2026.
    ("polly_autopilot", "nudges_off", "BOOLEAN NOT NULL DEFAULT FALSE"),
    ("polly_autopilot_queue", "followups_sent", "INTEGER NOT NULL DEFAULT 0"),
    ("polly_autopilot_queue", "announced_at", "TIMESTAMPTZ"),
    ("polly_autopilot_queue", "pitch_meta", "JSONB"),
)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _cursor(conn):
    return conn.cursor(cursor_factory=RealDictCursor)


def ensure_autopilot_tables(conn) -> None:
    global _TABLES_READY
    if _TABLES_READY:
        return
    cur = _cursor(conn)
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS polly_autopilot (
            creator_id INTEGER PRIMARY KEY,
            enabled BOOLEAN NOT NULL DEFAULT TRUE,
            monthly_target INTEGER NOT NULL DEFAULT 60,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS polly_autopilot_queue (
            id SERIAL PRIMARY KEY,
            creator_id INTEGER NOT NULL,
            brand_id INTEGER NOT NULL,
            brand_name TEXT,
            to_email TEXT NOT NULL,
            subject TEXT NOT NULL,
            body TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'draft',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            approved_at TIMESTAMPTZ,
            scheduled_for TIMESTAMPTZ,
            sent_at TIMESTAMPTZ,
            gmail_id TEXT,
            thread_id TEXT,
            message_id TEXT,
            error TEXT,
            followup_status TEXT,
            followup_due_at TIMESTAMPTZ,
            headsup_at TIMESTAMPTZ,
            followup_sent_at TIMESTAMPTZ,
            UNIQUE (creator_id, brand_id)
        )
        """
    )
    cur.execute("SELECT 1 FROM pg_indexes WHERE indexname = 'idx_polly_autopilot_due'")
    if not cur.fetchone():
        ensure_index(cur, "CREATE INDEX IF NOT EXISTS idx_polly_autopilot_due ON polly_autopilot_queue (status, scheduled_for)")
    # ALTER takes an exclusive lock even when the column exists, so only run the missing ones.
    cur.execute(
        """
        SELECT table_name || '.' || column_name AS col FROM information_schema.columns
        WHERE table_name IN ('polly_autopilot', 'polly_autopilot_queue')
        """
    )
    have = {r["col"] for r in cur.fetchall()}
    for table, column, ddl in _ADDED_COLUMNS:
        if f"{table}.{column}" not in have:
            ensure_columns(cur, f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {ddl}")
    conn.commit()
    _TABLES_READY = True


# ---------------------------------------------------------------------------
# Settings + queue
# ---------------------------------------------------------------------------

def parse_send_days(raw: Any) -> List[int]:
    days = sorted({int(ch) for ch in str(raw or "") if ch.isdigit() and int(ch) in WEEKDAYS})
    return days or list(WEEKDAYS)


def clamp_target(target: Any) -> int:
    """Snap to the next volume option up, so any saved number lands on 30, 60, 100 or 150."""
    try:
        value = int(target)
    except (TypeError, ValueError):
        return DEFAULT_MONTHLY_TARGET
    return next((opt for opt in TARGET_OPTIONS if value <= opt), TARGET_MAX)


def effective_target(stored: Any) -> int:
    """The target a saved row means today."""
    if stored is None or stored == LEGACY_DEFAULT_TARGET:
        return DEFAULT_MONTHLY_TARGET
    return clamp_target(stored)


def per_week(target: int) -> int:
    return max(1, -(-int(target) // 4))


def settings(conn, creator_id: int) -> Dict[str, Any]:
    ensure_autopilot_tables(conn)
    cur = _cursor(conn)
    cur.execute(
        "SELECT enabled, monthly_target, deal_focus, send_days, followups, send_via, nudges_off FROM polly_autopilot "
        "WHERE creator_id = %s",
        (creator_id,),
    )
    row = cur.fetchone() or {}
    focus = row.get("deal_focus") if row.get("deal_focus") in DEAL_FOCUS else "auto"
    followups = row.get("followups")
    out = {
        "enabled": bool(row["enabled"]) if row else True,
        "monthly_target": effective_target(row.get("monthly_target")),
        "deal_focus": focus,
        "send_days": parse_send_days(row.get("send_days")),
        "followups": int(followups) if followups is not None else DEFAULT_FOLLOWUPS,
        "send_via": row.get("send_via") or "gmail",
        "manual": (row.get("send_via") or "") == "manual",
        "nudges_off": bool(row.get("nudges_off")),
        "trial_started_at": None,
    }
    started = trial_started_at(conn, creator_id)
    if started:
        out.update(monthly_target=TARGET_MAX, send_days=list(ALL_DAYS), trial_started_at=started)
    return out


def trial_started_at(conn, creator_id: int) -> Optional[datetime]:
    """When the creator's 7-day trial began, while it runs (None otherwise)."""
    cur = _cursor(conn)
    cur.execute("SELECT subscription_status, subscription_started_at FROM creators WHERE id = %s", (creator_id,))
    row = cur.fetchone() or {}
    started = row.get("subscription_started_at")
    if row.get("subscription_status") != "trialing" or not started:
        return None
    started = started if started.tzinfo else started.replace(tzinfo=timezone.utc)
    return started if utc_now() - started < timedelta(days=7) else None


def update_settings(conn, creator_id: int, patch: Dict[str, Any]) -> Dict[str, Any]:
    """Validate and save any of: monthly_target, deal_focus, send_days, followups."""
    cols: Dict[str, Any] = {}
    if "monthly_target" in patch:
        cols["monthly_target"] = clamp_target(patch["monthly_target"])
        cols["target_source"] = "manual"
    if patch.get("deal_focus") in DEAL_FOCUS:
        cols["deal_focus"] = patch["deal_focus"]
    if "send_days" in patch:
        raw = patch["send_days"]
        days = parse_send_days("".join(str(d) for d in raw) if isinstance(raw, (list, tuple)) else raw)
        cols["send_days"] = "".join(str(d) for d in days)
    if patch.get("send_via") in ("gmail", "newcollab"):
        from services.pitch_relay import relay_available
        if patch["send_via"] == "gmail" or relay_available():
            cols["send_via"] = patch["send_via"]
            cols["nudges_off"] = False  # back on Autopilot: its reminders apply again
    elif patch.get("send_via") == "manual":
        # "I'll send my pitches myself": Autopilot off, and never a "connect Gmail" / "turn it back on" reminder.
        cols.update({"send_via": "manual", "enabled": False, "nudges_off": True})
    if "followups" in patch:
        try:
            cols["followups"] = max(0, min(len(FOLLOWUP_GAPS), int(patch["followups"])))
        except (TypeError, ValueError):
            pass
    if cols:
        ensure_autopilot_tables(conn)
        names = list(cols)
        cur = _cursor(conn)
        cur.execute(
            f"""
            INSERT INTO polly_autopilot (creator_id, {', '.join(names)}) VALUES (%s, {', '.join(['%s'] * len(names))})
            ON CONFLICT (creator_id) DO UPDATE SET {', '.join(f'{n} = EXCLUDED.{n}' for n in names)}, updated_at = NOW()
            """,
            (creator_id, *[cols[n] for n in names]),
        )
        conn.commit()
    return settings(conn, creator_id)


def sending_nudges_off(conn, creator_id: int) -> bool:
    """True when the creator never wants "connect Gmail / turn Autopilot back on" reminders."""
    try:
        ensure_autopilot_tables(conn)
        cur = _cursor(conn)
        cur.execute("SELECT nudges_off FROM polly_autopilot WHERE creator_id = %s", (creator_id,))
        row = cur.fetchone() or {}
        return bool(row.get("nudges_off"))
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        return False


def set_sending_nudges_off(conn, creator_id: int, off: bool = True) -> None:
    ensure_autopilot_tables(conn)
    cur = _cursor(conn)
    cur.execute(
        """
        INSERT INTO polly_autopilot (creator_id, enabled, nudges_off) VALUES (%s, FALSE, %s)
        ON CONFLICT (creator_id) DO UPDATE SET nudges_off = EXCLUDED.nudges_off, updated_at = NOW()
        """,
        (creator_id, bool(off)),
    )
    conn.commit()


def set_enabled(conn, creator_id: int, enabled: bool) -> None:
    ensure_autopilot_tables(conn)
    cur = _cursor(conn)
    cur.execute(
        """
        INSERT INTO polly_autopilot (creator_id, enabled) VALUES (%s, %s)
        ON CONFLICT (creator_id) DO UPDATE SET enabled = EXCLUDED.enabled, updated_at = NOW()
        """,
        (creator_id, bool(enabled)),
    )
    if enabled:
        # Turning Autopilot on leaves "I send them myself": back to the default sender, reminders apply again.
        cur.execute(
            "UPDATE polly_autopilot SET send_via = 'gmail', nudges_off = FALSE "
            "WHERE creator_id = %s AND send_via = 'manual'",
            (creator_id,),
        )
    conn.commit()


def month_counts(conn, creator_id: int) -> Dict[str, int]:
    ensure_autopilot_tables(conn)
    cur = _cursor(conn)
    cur.execute(
        """
        SELECT
          COUNT(*) FILTER (WHERE status = 'sent' AND sent_at >= date_trunc('month', NOW())) AS sent,
          COALESCE(SUM(GREATEST(followups_sent, 1)) FILTER (
              WHERE followup_sent_at >= date_trunc('month', NOW())), 0) AS followups,
          COUNT(*) FILTER (WHERE status = 'approved') AS scheduled,
          COUNT(*) FILTER (WHERE status = 'draft') AS drafts,
          COUNT(*) FILTER (WHERE status = 'sent' AND sent_at >= date_trunc('month', NOW()) AND EXISTS (
              SELECT 1 FROM polly_timeline_events e
              WHERE e.creator_id = q.creator_id AND e.brand_id = q.brand_id
                AND e.event_type = ANY(%s) AND e.occurred_at >= q.sent_at
          )) AS replied
        FROM polly_autopilot_queue q WHERE creator_id = %s
        """,
        (list(REPLIED_EVENTS), creator_id),
    )
    row = cur.fetchone() or {}
    return {k: int(row.get(k) or 0) for k in ("sent", "followups", "scheduled", "drafts", "replied")}


def queued_brand_ids(conn, creator_id: int) -> List[int]:
    ensure_autopilot_tables(conn)
    cur = _cursor(conn)
    cur.execute(
        "SELECT brand_id FROM polly_autopilot_queue WHERE creator_id = %s AND status <> 'skipped'",
        (creator_id,),
    )
    return [int(r["brand_id"]) for r in cur.fetchall()]


def set_monthly_target(conn, creator_id: int, target: int) -> int:
    return update_settings(conn, creator_id, {"monthly_target": target})["monthly_target"]


def batch_size(counts: Dict[str, int], target: int) -> int:
    """How many new brands to plan now: a week's worth, never past the monthly target."""
    left = max(0, int(target) - counts.get("sent", 0) - counts.get("scheduled", 0) - counts.get("drafts", 0))
    return min(per_week(target), left)


def refill_size(counts: Dict[str, int], target: int) -> int:
    """How many drafts the cron writes so a week's worth is always waiting, never past the target."""
    pending = counts.get("scheduled", 0) + counts.get("drafts", 0)
    left = int(target) - counts.get("sent", 0) - pending
    return max(0, min(per_week(target) - pending, left))


def sends_per_day(target: int, days: List[int]) -> int:
    """Enough per send day to fit the week's batch: at most STANDARD_MAX_PER_DAY on the standard volumes, and at
    most MAX_SENDS_PER_DAY on the 20-a-day plan."""
    ceiling = MAX_SENDS_PER_DAY if int(target) > STANDARD_TARGET_MAX else STANDARD_MAX_PER_DAY
    return min(ceiling, max(1, -(-per_week(target) // len(days or WEEKDAYS))))


def add_draft(conn, creator_id: int, brand_id: int, brand_name: str, to_email: str,
              subject: str, body: str, announced: bool = False,
              meta: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """``announced`` when the creator wrote it in the panel, so the cron doesn't email about it.
    ``meta``: how the pitch was written (writer, subject variant, product, ideas) for follow-ups and learning."""
    import json as _json

    # Queued pitches show the final text: the creator's kit link with this brand's tracking token.
    try:
        from services.kit_guard import with_kit
        from services.kit_view_tracking import track_kit_links
        body = track_kit_links(with_kit(conn, creator_id, body or ""), creator_id, brand_id)
    except Exception as err:
        print(f"[Polly autopilot] kit link on draft skipped: {err}")
        try:
            conn.rollback()
        except Exception:
            pass
    ensure_autopilot_tables(conn)
    cur = _cursor(conn)
    cur.execute(
        """
        INSERT INTO polly_autopilot_queue
          (creator_id, brand_id, brand_name, to_email, subject, body, status, announced_at, pitch_meta)
        VALUES (%s, %s, %s, %s, %s, %s, 'draft', CASE WHEN %s THEN NOW() END, %s::jsonb)
        ON CONFLICT (creator_id, brand_id) DO UPDATE
          SET brand_name = EXCLUDED.brand_name, to_email = EXCLUDED.to_email, subject = EXCLUDED.subject,
              body = EXCLUDED.body, status = 'draft', error = NULL, created_at = NOW(),
              announced_at = EXCLUDED.announced_at, pitch_meta = EXCLUDED.pitch_meta
          WHERE polly_autopilot_queue.status IN ('draft', 'approved', 'skipped', 'failed')
        RETURNING id, brand_id, brand_name, to_email, subject, body, status
        """,
        (creator_id, brand_id, brand_name, to_email, subject, body, bool(announced),
         _json.dumps(meta, default=str) if meta else None),
    )
    row = cur.fetchone()
    conn.commit()
    return dict(row) if row else {}


def requeue_account_failures(conn, creator_id: int) -> int:
    """After a Gmail reconnect: pitches that failed because of the account (not the brand) go out again."""
    ensure_autopilot_tables(conn)
    cur = conn.cursor()
    cur.execute(
        """UPDATE polly_autopilot_queue SET status = 'draft', error = NULL, scheduled_for = NULL
           WHERE creator_id = %s AND status = 'failed'
             AND (error ILIKE '%%mail service not enabled%%' OR error ILIKE '%%no Gmail inbox%%')""",
        (creator_id,),
    )
    conn.commit()
    return cur.rowcount


def list_items(conn, creator_id: int, limit: int = 40) -> List[Dict[str, Any]]:
    ensure_autopilot_tables(conn)
    cur = _cursor(conn)
    cur.execute(
        """
        SELECT id, brand_id, brand_name, to_email, subject, body, status, scheduled_for, sent_at,
               followup_status, followup_due_at, followup_sent_at, error
        FROM polly_autopilot_queue
        WHERE creator_id = %s AND status <> 'skipped'
          AND (status IN ('draft', 'approved', 'failed') OR sent_at >= date_trunc('month', NOW()))
        ORDER BY CASE status WHEN 'draft' THEN 0 WHEN 'approved' THEN 1 WHEN 'failed' THEN 2 ELSE 3 END,
                 COALESCE(scheduled_for, sent_at, created_at)
        LIMIT %s
        """,
        (creator_id, limit),
    )
    out = []
    for r in cur.fetchall():
        item = dict(r)
        for key in ("scheduled_for", "sent_at", "followup_due_at", "followup_sent_at"):
            if item.get(key):
                item[key] = item[key].isoformat()
        out.append(item)
    return out


def update_draft(conn, creator_id: int, item_id: int, subject: str, body: str) -> bool:
    cur = _cursor(conn)
    cur.execute(
        """
        UPDATE polly_autopilot_queue SET subject = %s, body = %s
        WHERE id = %s AND creator_id = %s AND status IN ('draft', 'approved')
        """,
        ((subject or "").strip()[:250], (body or "").strip()[:8000], item_id, creator_id),
    )
    conn.commit()
    return cur.rowcount > 0


def skip_item(conn, creator_id: int, item_id: int) -> bool:
    cur = _cursor(conn)
    cur.execute(
        """
        UPDATE polly_autopilot_queue SET status = 'skipped', scheduled_for = NULL
        WHERE id = %s AND creator_id = %s AND status IN ('draft', 'approved', 'failed')
        """,
        (item_id, creator_id),
    )
    conn.commit()
    return cur.rowcount > 0


def next_slots(count: int, after: datetime, rng: Optional[random.Random] = None,
               days: Optional[List[int]] = None, per_day: int = 1) -> List[datetime]:
    """Send slots on the creator's send days in the afternoon UTC window (US morning, EU afternoon)."""
    rng = rng or random.Random()
    allowed = set(days or WEEKDAYS)
    slots: List[datetime] = []
    day = after.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    while len(slots) < count:
        if day.weekday() in allowed:
            picked = []
            for _ in range(max(1, per_day)):
                slot = day.replace(hour=rng.randint(SEND_WINDOW_UTC[0], SEND_WINDOW_UTC[1] - 1),
                                   minute=rng.randint(0, 59))
                if slot > after and slot not in picked:
                    picked.append(slot)
            slots.extend(sorted(picked)[:count - len(slots)])
        day += timedelta(days=1)
    return slots


def approve(conn, creator_id: int, item_ids: List[int], now: Optional[datetime] = None) -> List[Dict[str, Any]]:
    """Schedule approved drafts after anything already queued, on the creator's send days."""
    now = now or utc_now()
    ids = [int(i) for i in item_ids or [] if str(i).isdigit()]
    if not ids:
        return []
    prefs = settings(conn, creator_id)
    days = prefs["send_days"]
    per_day = daily_sends(conn, creator_id, prefs, now)
    cur = _cursor(conn)
    cur.execute(
        "SELECT MAX(scheduled_for) AS last FROM polly_autopilot_queue WHERE creator_id = %s AND status = 'approved'",
        (creator_id,),
    )
    last = (cur.fetchone() or {}).get("last")
    start = max(now, last) if last else now
    cur.execute(
        "SELECT id FROM polly_autopilot_queue WHERE creator_id = %s AND status = 'draft' AND id = ANY(%s) ORDER BY id",
        (creator_id, ids),
    )
    rows = [r["id"] for r in cur.fetchall()]
    if prefs.get("trial_started_at"):
        # Trial: each day follows the ramp (3, 4, then 5), counting what that day already holds.
        since = gmail_connected_at(conn, creator_id) or prefs["trial_started_at"]
        slots = trial_slots(len(rows), now, since, booked_per_day(conn, creator_id, now),
                            first=_never_sent(conn, creator_id))
    else:
        slots = schedule_slots(conn, creator_id, len(rows), start, now, days, per_day, first=not last,
                               booked=booked_per_day(conn, creator_id, now))
    out = []
    for item_id, slot in zip(rows, slots):
        cur.execute(
            """
            UPDATE polly_autopilot_queue SET status = 'approved', approved_at = NOW(), scheduled_for = %s
            WHERE id = %s RETURNING id, brand_name, scheduled_for
            """,
            (slot, item_id),
        )
        row = cur.fetchone()
        if row:
            out.append({"id": row["id"], "brand_name": row["brand_name"], "scheduled_for": row["scheduled_for"].isoformat()})
    conn.commit()
    return out


def sent_last_24h(conn, creator_id: int, now: Optional[datetime] = None) -> int:
    """Pitches that went out from this creator's Gmail in the last 24 hours (Autopilot and chat sends alike)."""
    now = now or utc_now()
    cur = _cursor(conn)
    cur.execute("SELECT COUNT(*) AS n FROM polly_autopilot_queue WHERE creator_id = %s AND sent_at >= %s",
                (creator_id, now - timedelta(hours=24)))
    row = cur.fetchone() or {}
    return int((row.get("n") if isinstance(row, dict) else row[0]) or 0)


def send_room_today(conn, creator_id: int, now: Optional[datetime] = None) -> int:
    """How many more new pitches may leave this Gmail in the next send: MAX_SENDS_PER_DAY in any 24 hours, the
    same ceiling Autopilot uses, so tapping send in chat can't push 160 pitches out of a personal Gmail in a day."""
    return max(0, MAX_SENDS_PER_DAY - sent_last_24h(conn, creator_id, now))


# A follow-up that fails this many times in a row is cancelled instead of retried on every cron run.
FOLLOWUP_MAX_FAILS = 3
_FU_FAIL_RE = re.compile(r"^followup_failed:(\d+)")


def gmail_connected_at(conn, creator_id: int) -> Optional[datetime]:
    cur = _cursor(conn)
    cur.execute("SELECT connected_at FROM polly_gmail_accounts WHERE creator_id = %s AND revoked_at IS NULL",
                (creator_id,))
    row = cur.fetchone()
    at = (row or {}).get("connected_at")
    return (at if at.tzinfo else at.replace(tzinfo=timezone.utc)) if at else None


def daily_sends(conn, creator_id: int, prefs: Dict[str, Any], now: datetime) -> int:
    """Pitches per send day: the creator's plan, held to WARMUP_PER_DAY for a freshly connected Gmail."""
    connected = gmail_connected_at(conn, creator_id)
    if prefs.get("trial_started_at"):
        return trial_daily_sends(connected or prefs["trial_started_at"], now)
    per_day = sends_per_day(prefs["monthly_target"], prefs["send_days"])
    if connected and now - connected < WARMUP_DAYS:
        return min(per_day, WARMUP_PER_DAY)
    if per_day > RAMP_FLOOR:
        return min(per_day, ramp_cap(best_recent_day(conn, creator_id, now)))
    return per_day


def trial_daily_sends(since: datetime, now: datetime) -> int:
    """Trial ramp by day since Gmail was connected (or the trial began): 3, 4, then 5 a day."""
    since = since if since.tzinfo else since.replace(tzinfo=timezone.utc)
    day = max(0, (now - since).days)
    return TRIAL_RAMP[min(day, len(TRIAL_RAMP) - 1)]


def ramp_cap(best_day: int) -> int:
    """High-volume plans grow with what the Gmail actually sent: 8 -> 12 -> 18 -> 20 over a few send days."""
    return max(RAMP_FLOOR, int(-(-int(best_day or 0) * RAMP_GROWTH // 1)))


def best_recent_day(conn, creator_id: int, now: datetime) -> int:
    """Most pitches sent on one day in the last RAMP_LOOKBACK (0 when none)."""
    cur = _cursor(conn)
    cur.execute("""
        SELECT COALESCE(MAX(n), 0) AS best FROM (
            SELECT COUNT(*) AS n FROM polly_autopilot_queue
            WHERE creator_id = %s AND sent_at IS NOT NULL AND sent_at >= %s
            GROUP BY (sent_at AT TIME ZONE 'UTC')::date
        ) d
    """, (creator_id, now - RAMP_LOOKBACK))
    row = cur.fetchone() or {}
    return int((row.get("best") if isinstance(row, dict) else row[0]) or 0)


def _never_sent(conn, creator_id: int) -> bool:
    cur = _cursor(conn)
    cur.execute("SELECT 1 FROM polly_autopilot_queue WHERE creator_id = %s AND sent_at IS NOT NULL LIMIT 1",
                (creator_id,))
    return cur.fetchone() is None


def schedule_slots(conn, creator_id: int, count: int, start: datetime, now: datetime, days: List[int],
                   per_day: int, first: bool = False, booked: Optional[Dict[Any, int]] = None) -> List[datetime]:
    """Send slots for approved drafts. A creator's very first pitches go out minutes from now (any day or
    hour), so Pro starts working the day Gmail connects; the rest fill their send days, each up to the day's
    number, earliest day first (today included while the send window is open)."""
    if count <= 0:
        return []
    if first and _never_sent(conn, creator_id):
        today = [now + FIRST_SEND_GAP * (i + 1) for i in range(min(per_day, count))]
        tomorrow = now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
        return today + capacity_slots(count - len(today), tomorrow, days, per_day, booked)
    if booked is None:
        booked = booked_per_day(conn, creator_id, now)
    return capacity_slots(count, now, days, per_day, booked)


def capacity_slots(count: int, now: datetime, days: List[int], per_day: int, booked: Optional[Dict[Any, int]],
                   rng: Optional[random.Random] = None, horizon_days: int = 120) -> List[datetime]:
    """Fill each send day up to ``per_day`` minus what it already holds, earliest day first, at random minutes
    of the afternoon UTC send window (today only from 5 minutes ahead).

    Replaces "after the last booking" scheduling (next_slots), which left whole send days empty: one pitch
    approved at a time started after the latest slot, and a random time drawn earlier than it pushed the
    pitch to the next day (Nov 25 2026: three Pro creators had nothing scheduled on a Wednesday while 55
    pitches waited on later days)."""
    rng = rng or random.Random()
    allowed = set(days or WEEKDAYS)
    booked = dict(booked or {})
    per_day = max(1, int(per_day or 1))
    now = now.astimezone(timezone.utc)
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    slots: List[datetime] = []
    for _ in range(horizon_days):
        if len(slots) >= count:
            break
        if day.weekday() in allowed:
            window_start = day.replace(hour=SEND_WINDOW_UTC[0])
            window_end = day.replace(hour=SEND_WINDOW_UTC[1])
            earliest = max(window_start, now + timedelta(minutes=5))
            room = max(0, per_day - booked.get(day.date(), 0))
            if room and earliest < window_end:
                span = max(1, int((window_end - earliest).total_seconds() // 60))
                take = min(room, count - len(slots))
                picked = sorted(earliest + timedelta(minutes=m) for m in rng.sample(range(span), min(take, span)))
                slots.extend(picked)
                booked[day.date()] = booked.get(day.date(), 0) + len(picked)
        day += timedelta(days=1)
    return slots[:count]


def pull_forward(conn, creator_id: int, now: Optional[datetime] = None) -> int:
    """Self-healing: while today's send window is open and today holds fewer than the creator's daily number,
    move the earliest pitches booked for later days into today. Returns how many moved."""
    now = (now or utc_now()).astimezone(timezone.utc)
    prefs = settings(conn, creator_id)
    days = set(prefs.get("send_days") or WEEKDAYS)
    if now.weekday() not in days:
        return 0
    window_end = now.replace(hour=SEND_WINDOW_UTC[1], minute=0, second=0, microsecond=0)
    if now + timedelta(minutes=10) >= window_end:
        return 0
    today = now.date()
    room = daily_sends(conn, creator_id, prefs, now) - booked_per_day(conn, creator_id, now).get(today, 0)
    if room <= 0:
        return 0
    cur = _cursor(conn)
    cur.execute("""
        SELECT id FROM polly_autopilot_queue
        WHERE creator_id = %s AND status = 'approved' AND scheduled_for >= %s
          AND COALESCE(error, '') NOT LIKE 'verify_pending%%'
        ORDER BY scheduled_for LIMIT %s
    """, (creator_id, window_end.replace(hour=0) + timedelta(days=1), room))
    ids = [r["id"] for r in cur.fetchall()]
    if not ids:
        return 0
    slots = capacity_slots(len(ids), now, [now.weekday()], len(ids), {}, horizon_days=1)
    for item_id, slot in zip(ids, slots):
        cur.execute("UPDATE polly_autopilot_queue SET scheduled_for = %s WHERE id = %s", (slot, item_id))
    conn.commit()
    return len(slots)


def pull_forward_all(conn, now: Optional[datetime] = None, limit: int = 200) -> int:
    """pull_forward for every enabled creator with pitches waiting on later days (from the send cron)."""
    now = (now or utc_now()).astimezone(timezone.utc)
    if not (SEND_WINDOW_UTC[0] <= now.hour < SEND_WINDOW_UTC[1]):
        return 0
    cur = _cursor(conn)
    cur.execute("""
        SELECT DISTINCT q.creator_id FROM polly_autopilot_queue q
        JOIN polly_autopilot a ON a.creator_id = q.creator_id AND a.enabled
        WHERE q.status = 'approved' AND q.scheduled_for >= %s
        LIMIT %s
    """, (now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1), limit))
    moved = 0
    for row in cur.fetchall():
        try:
            moved += pull_forward(conn, int(row["creator_id"]), now)
        except Exception as err:  # one creator never stops the send run
            print(f"[Polly autopilot] pull forward skipped creator={row['creator_id']}: {err}")
            try:
                conn.rollback()
            except Exception:
                pass
    return moved


def booked_per_day(conn, creator_id: int, now: datetime) -> Dict[Any, int]:
    """Pitches already sent or scheduled per UTC day, from today on."""
    cur = _cursor(conn)
    cur.execute(
        """
        SELECT (COALESCE(sent_at, scheduled_for) AT TIME ZONE 'UTC')::date AS d, COUNT(*) AS n
        FROM polly_autopilot_queue
        WHERE creator_id = %s AND status IN ('approved', 'sent') AND COALESCE(sent_at, scheduled_for) >= %s
        GROUP BY 1
        """,
        (creator_id, now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)),
    )
    return {r["d"]: int(r["n"]) for r in cur.fetchall()}


def trial_slots(count: int, now: datetime, since: datetime, booked: Dict[Any, int], first: bool = False,
                rng: Optional[random.Random] = None, horizon_days: int = 30) -> List[datetime]:
    """Send slots for a trialing creator, every day of the week, each day capped by the trial ramp
    (trial_daily_sends for that day) minus what it already holds. The very first pitches go out minutes from now;
    the rest land in the afternoon UTC send window. Replaces batch scheduling, which stacked a full day's quota on
    top of each previous batch (Nov 2026: one trialist got 9, 5, 6, 4, 10, 2 instead of 5, 8, 12, 18, 20)."""
    rng = rng or random.Random()
    now = now.astimezone(timezone.utc)
    since = since if since.tzinfo else since.replace(tzinfo=timezone.utc)
    booked = dict(booked or {})
    slots: List[datetime] = []
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if first:
        room = max(0, trial_daily_sends(since, now) - booked.get(day.date(), 0))
        for i in range(min(room, count)):
            slots.append(now + FIRST_SEND_GAP * (i + 1))
        booked[day.date()] = booked.get(day.date(), 0) + len(slots)
    for _ in range(horizon_days):
        if len(slots) >= count:
            break
        window_start = day.replace(hour=SEND_WINDOW_UTC[0])
        window_end = day.replace(hour=SEND_WINDOW_UTC[1])
        earliest = max(window_start, now + timedelta(minutes=5))
        if earliest < window_end:
            cap = trial_daily_sends(since, max(earliest, window_start + (window_end - window_start) / 2))
            room = max(0, cap - booked.get(day.date(), 0))
            span = int((window_end - earliest).total_seconds() // 60)
            picked = sorted({earliest + timedelta(minutes=rng.randint(0, max(0, span - 1)))
                             for _ in range(min(room, count - len(slots)))})
            slots.extend(picked)
            booked[day.date()] = booked.get(day.date(), 0) + len(picked)
        day += timedelta(days=1)
    return slots[:count]


def prioritize_fill(conn, creator_id: int) -> None:
    """Put this creator first in the next fill run (e.g. right after Gmail connects)."""
    ensure_autopilot_tables(conn)
    cur = _cursor(conn)
    cur.execute("UPDATE polly_autopilot SET filled_at = NULL, fill_blocked = NULL WHERE creator_id = %s",
                (creator_id,))
    conn.commit()


# ---------------------------------------------------------------------------
# Follow-up copy
# ---------------------------------------------------------------------------

def compose_followup(first_name: str, brand_name: str, subject: str, wave: int = 1) -> Dict[str, str]:
    name = (brand_name or "your team").strip()
    subj = (subject or f"{name} collab").strip()
    if not subj.lower().startswith("re:"):
        subj = f"Re: {subj}"
    sign = (first_name or "").strip()
    if wave >= 2:
        middle = (
            f"One last nudge on this. If the timing isn't right for {name}, no worries at all. "
            "If it is, I'd love to send over a quick concept."
        )
    else:
        middle = (
            f"Bumping my note below in case it got buried. I'd still love to create for {name}. "
            "Happy to share a quick concept first if that helps."
        )
    body = "Hi,\n\n" + middle + "\n\nThanks!" + (f"\n{sign}" if sign else "")
    return {"subject": subj, "body": body}


# ---------------------------------------------------------------------------
# Cron
# ---------------------------------------------------------------------------

def _quality_check(conn, item: Dict[str, Any]) -> Dict[str, Any]:
    """services.send_quality.check with the creator's first name and the other brands they pitch (a template
    left with another brand's name in it). Never blocks a send on its own error."""
    from services.send_quality import check
    try:
        cur = _cursor(conn)
        cur.execute("""SELECT DISTINCT brand_name FROM polly_autopilot_queue
                       WHERE creator_id = %s AND brand_id <> %s AND brand_name IS NOT NULL
                         AND created_at > NOW() - INTERVAL '120 days'""", (item["creator_id"], item["brand_id"]))
        others = [r["brand_name"] for r in cur.fetchall()]
        meta = item.get("pitch_meta") if isinstance(item.get("pitch_meta"), dict) else {}
        out = check({**item, "product": meta.get("product") or ""},
                    creator_first=_creator_names(conn, item["creator_id"])["first"], other_brands=others)
        off = _off_niche_hold(conn, item)
        if off:
            out["holds"] = list(out.get("holds") or []) + [off]
        mismatch = _brand_mismatch_hold(conn, item)
        if mismatch:
            out["holds"] = list(out.get("holds") or []) + [mismatch]
        return out
    except Exception as err:  # noqa: BLE001
        print(f"[Polly autopilot] quality check skipped for item {item.get('id')}: {err}")
        try:
            conn.rollback()
        except Exception:
            pass
        return {"subject": item.get("subject"), "body": item.get("body"), "fixes": [], "holds": []}


def _brand_mismatch_hold(conn, item: Dict[str, Any]) -> Optional[str]:
    """'brand_mismatch:<domain>' when the brand's name doesn't belong to its website or the inbox we'd send to
    (a "Hi SHEIN team" pitch landing at masonhome.in). Nothing for the creator to fix: skipped quietly."""
    from services.brand_identity import name_matches_site

    cur = _cursor(conn)
    cur.execute("SELECT website, description FROM pr_brands WHERE id = %s", (item.get("brand_id"),))
    row = cur.fetchone() or {}
    name = item.get("brand_name") or ""
    if name_matches_site(name, row.get("website"), row.get("description"), item.get("to_email")):
        return None
    return f"brand_mismatch:{str(item.get('to_email') or '').split('@')[-1]}"[:120]


def _off_niche_hold(conn, item: Dict[str, Any]) -> Optional[str]:
    """'off_niche:<category>' for a beauty/skincare/makeup/haircare brand queued for a creator with no beauty
    signal (picked niches, content, bio), unless the creator saved or picked that brand themselves. Catches pitches
    queued before the Dec 2026 matching fix, and anything a future matching change lets through."""
    from services.thanos import niches as N

    cur = _cursor(conn)
    cur.execute("""
        SELECT LOWER(COALESCE(b.category, '')) AS category, c.creator_niches, c.bio,
               p.primary_niche, p.secondary_niches, p.raw_bio, p.content_themes,
               EXISTS (SELECT 1 FROM creator_brand_targets t
                       WHERE t.creator_id = c.id AND t.brand_id = b.id) AS targeted,
               EXISTS (SELECT 1 FROM creator_pipeline cp
                       WHERE cp.creator_id = c.id AND cp.brand_id = b.id AND cp.stage = 'saved') AS saved
        FROM creators c
        JOIN pr_brands b ON b.id = %s
        LEFT JOIN LATERAL (SELECT * FROM creator_profile_data d WHERE d.user_id = c.user_id
                           ORDER BY d.scraped_at DESC NULLS LAST LIMIT 1) p ON TRUE
        WHERE c.id = %s
    """, (item.get("brand_id"), item.get("creator_id")))
    row = cur.fetchone()
    if not row or row.get("category") not in N.BEAUTY_FAMILY or row.get("targeted") or row.get("saved"):
        return None
    scrape = {"primary_niche": row.get("primary_niche"), "secondary_niches": row.get("secondary_niches") or [],
              "raw_bio": row.get("raw_bio"), "content_themes": row.get("content_themes") or []}
    interests = N.inferred_interests(list(row.get("creator_niches") or []), scrape, row.get("bio") or "")
    if N.beauty_signal(interests, scrape, row.get("bio") or ""):
        return None
    return f"off_niche:{row['category']}"


def _creator_names(conn, creator_id: int) -> Dict[str, str]:
    cur = _cursor(conn)
    cur.execute(
        "SELECT u.first_name, u.last_name FROM creators c JOIN users u ON u.id = c.user_id WHERE c.id = %s",
        (creator_id,),
    )
    row = cur.fetchone() or {}
    first = (row.get("first_name") or "").strip()
    last = (row.get("last_name") or "").strip()
    return {"first": first.split()[0].capitalize() if first else "", "full": " ".join(p for p in (first, last) if p)}


def _brand_closed(conn, creator_id: int, brand_id: int, since: Optional[datetime]) -> bool:
    cur = _cursor(conn)
    cur.execute(
        """
        SELECT 1 FROM polly_timeline_events
        WHERE creator_id = %s AND brand_id = %s AND event_type = ANY(%s)
          AND (%s::timestamptz IS NULL OR occurred_at >= %s::timestamptz)
        LIMIT 1
        """,
        (creator_id, brand_id, list(REPLY_EVENTS), since, since),
    )
    return cur.fetchone() is not None


def _already_pitched(conn, creator_id: int, brand_id: int) -> bool:
    cur = _cursor(conn)
    cur.execute(
        "SELECT 1 FROM polly_timeline_events WHERE creator_id = %s AND brand_id = %s AND event_type = 'pitch_sent' LIMIT 1",
        (creator_id, brand_id),
    )
    return cur.fetchone() is not None


def _followed_up_by_hand(conn, creator_id: int, brand_id: int, sent_at: Optional[datetime]) -> bool:
    """``sent_at`` is our last email in the thread, so our own follow-up events don't count."""
    if not sent_at:
        return False
    cur = _cursor(conn)
    cur.execute(
        """
        SELECT 1 FROM polly_timeline_events
        WHERE creator_id = %s AND brand_id = %s AND event_type = 'pitch_sent' AND occurred_at > %s
        LIMIT 1
        """,
        (creator_id, brand_id, sent_at + timedelta(hours=1)),
    )
    return cur.fetchone() is not None


def _hold_day4_nudge(conn, creator_id: int, brand_id: int, until: datetime) -> None:
    """Autopilot owns the day-4 follow-up, so the manual day-4 nudge waits."""
    from services.polly_tracker import OPEN_STATUSES

    cur = _cursor(conn)
    cur.execute(
        """
        UPDATE polly_tasks SET snoozed_until = %s
        WHERE creator_id = %s AND brand_id = %s AND type = 'follow_up_due'
          AND status = ANY(%s) AND COALESCE(metadata->>'wave', '4') = '4'
        """,
        (until, creator_id, brand_id, list(OPEN_STATUSES)),
    )
    conn.commit()


def _close_day4_task(conn, creator_id: int, brand_id: int) -> None:
    from services.polly_tracker import OPEN_STATUSES

    cur = _cursor(conn)
    cur.execute(
        """
        UPDATE polly_tasks SET status = 'completed', outcome = 'autopilot_followup'
        WHERE creator_id = %s AND brand_id = %s AND type = 'follow_up_due'
          AND status = ANY(%s) AND COALESCE(metadata->>'wave', '4') = '4'
        """,
        (creator_id, brand_id, list(OPEN_STATUSES)),
    )
    conn.commit()


def post_thread_note(conn, creator_id: int, text: str, chips: Optional[List[Dict]] = None,
                     pitched: Optional[Dict[str, Any]] = None, dedupe_key: str = "",
                     within: Optional[timedelta] = None) -> bool:
    """Append a Polly note; ``pitched`` also marks that brand as pitched so chat stops suggesting it.

    Skips the note (False) when Polly just said the same thing, or ``dedupe_key`` went out inside ``within``.
    """
    from services.polly import mark_pitched
    from services.polly_memory import (
        load_thread, note_sent_within, record_note_sent, repeats_recent_note, save_thread,
    )

    thread = load_thread(conn, creator_id)
    messages = list(thread.get("messages") or [])
    notes = thread.get("notes") or {}
    if pitched:
        notes = mark_pitched(notes, pitched)
    repeat = repeats_recent_note(messages, text) or bool(
        dedupe_key and within and note_sent_within(conn, creator_id, dedupe_key, within)
    )
    if not repeat:
        messages.append({"role": "assistant", "kind": "autopilot", "content": text, "task_chips": chips or []})
    if repeat and not pitched:
        return False
    save_thread(conn, creator_id, messages, thread.get("suggested_brands") or [], notes=notes)
    if dedupe_key and not repeat:
        record_note_sent(conn, creator_id, dedupe_key)
    return not repeat


def _default_headsup_email(conn, creator_id: int, brands: List[Dict[str, Any]]) -> None:
    """One email a day naming tomorrow's follow-ups, so a brand that already replied can be held."""
    from services.polly_alerts import (
        _default_send, _log_email, _recently_emailed, _recipient, _unsubscribe_url, chip_link, render_email,
    )
    from html import escape

    if not brands or _recently_emailed(conn, creator_id, ["autopilot_headsup"], timedelta(hours=20)):
        return
    who = _recipient(conn, creator_id, kind="autopilot_headsup")
    if not who:
        return
    unsub = _unsubscribe_url(who["user_id"])
    names = [b["brand_name"] for b in brands]
    subject = f"Tomorrow I follow up with {_join(names)}"
    lines = [
        "These pitches went out 3 days ago: "
        + ", ".join(f"<strong>{escape(n)}</strong>" for n in names)
        + ". Tomorrow I send a short follow-up in the same Gmail thread.",
        "If one already replied, tap it and I'll hold that follow-up.",
    ]
    buttons = [{"label": f"Got a reply from {b['brand_name']}?", "href": chip_link(
        "checkin_replied", brand_id=b["brand_id"], brand_name=b["brand_name"], kind="autopilot_headsup")}
        for b in brands[:3]]
    result = _default_send(who["email"], subject, render_email(who["first"], subject, lines, buttons, unsub),
                           unsub, "autopilot_headsup")
    _log_email(conn, creator_id, "autopilot_headsup", None, None, subject, result)


def _join(names: List[str]) -> str:
    names = [n for n in names if n]
    if len(names) <= 1:
        return "".join(names)
    return ", ".join(names[:-1]) + " and " + names[-1]


# ---------------------------------------------------------------------------
# The daily line: one Polly message per day with everything Autopilot did
# ---------------------------------------------------------------------------

def day_key(now: Optional[datetime] = None) -> str:
    return (now or utc_now()).strftime("%Y-%m-%d")


def load_day_facts(conn, creator_id: int, now: Optional[datetime] = None) -> Dict[str, Any]:
    now = now or utc_now()
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    rows = _due(conn, """
        SELECT brand_id, brand_name, status, sent_at, followup_sent_at, followup_status, scheduled_for
        FROM polly_autopilot_queue
        WHERE creator_id = %s AND (sent_at >= %s OR followup_sent_at >= %s
                                   OR followup_status = 'headsup' OR status = 'approved')
        ORDER BY COALESCE(sent_at, scheduled_for)
    """, (creator_id, start, start))
    named = lambda r: {"brand_id": r.get("brand_id"), "brand_name": r.get("brand_name") or "a brand"}
    return {
        "sent": [named(r) for r in rows if r.get("sent_at") and r["sent_at"] >= start],
        "followups": [named(r) for r in rows if r.get("followup_sent_at") and r["followup_sent_at"] >= start],
        "tomorrow": [named(r) for r in rows if r.get("followup_status") == "headsup"],
        "next": [named(r) for r in rows if r.get("status") == "approved"],
    }


def _bold(rows: List[Dict[str, Any]], limit: int = 5) -> str:
    names = [f"**{r['brand_name']}**" for r in rows[:limit]]
    more = len(rows) - limit
    return _join(names + ([f"{more} more"] if more > 0 else []))


def daily_line(facts: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The day's Autopilot work as one message, or None when there's nothing to say."""
    sent, follows = facts.get("sent") or [], facts.get("followups") or []
    tomorrow, nxt = facts.get("tomorrow") or [], facts.get("next") or []
    parts = []
    if sent or follows:
        today = []
        if sent:
            today.append(f"{len(sent)} pitch{'es' if len(sent) != 1 else ''} sent from your Gmail ({_bold(sent)})")
        if follows:
            today.append(f"🔁 {len(follows)} follow-up{'s' if len(follows) != 1 else ''} ({_bold(follows)})")
        parts.append("✉️ **Today:** " + " · ".join(today) + ".")
    if tomorrow:
        parts.append(f"Tomorrow I follow up with {_bold(tomorrow)}. To skip one, tap it.")
    if nxt and (sent or follows or tomorrow):
        parts.append(f"Next up: {_bold(nxt, 3)}.")
    elif nxt:
        parts.append(f"✉️ **Lined up:** {_bold(nxt, 3)}. They go out from your Gmail, a few each weekday.")
    if not parts:
        return None
    # Dec 2026: no "Got a reply?" chips. Skipping logs a 'dropped' event, which holds the follow-up.
    chips = [{"id": "move_on", "label": f"Skip {b['brand_name']} follow-up", "action": "task_act",
              "brand_id": b["brand_id"], "brand_name": b["brand_name"]} for b in tomorrow[:3]]
    return {"text": "\n\n".join(parts), "chips": chips}


def post_daily_line(conn, creator_id: int, now: Optional[datetime] = None,
                    pitched: Optional[List[Dict[str, Any]]] = None) -> bool:
    """Write today's line, replacing the one already posted today so Polly sends one message a day."""
    from services.polly import mark_pitched
    from services.polly_memory import load_thread, save_thread

    now = now or utc_now()
    line = daily_line(load_day_facts(conn, creator_id, now))
    thread = load_thread(conn, creator_id)
    notes = thread.get("notes") or {}
    for brand in pitched or []:
        notes = mark_pitched(notes, brand)
    messages = list(thread.get("messages") or [])
    key = day_key(now)
    old = next((m for m in messages if isinstance(m, dict) and m.get("daily") == key), None)
    if line and old and old.get("content") == line["text"] and not pitched:
        return False
    if not line and not pitched:
        return False
    if line:
        messages = [m for m in messages if m is not old]
        messages.append({"role": "assistant", "kind": "autopilot", "daily": key,
                         "content": line["text"], "task_chips": line["chips"]})
    save_thread(conn, creator_id, messages, thread.get("suggested_brands") or [], notes=notes)
    return bool(line)


def _due(conn, sql: str, params: tuple) -> List[Dict[str, Any]]:
    cur = _cursor(conn)
    cur.execute(sql, params)
    return [dict(r) for r in cur.fetchall()]


# Autopilot is a Pro feature: the same rule as the in-app Pro check (unlocks or subscription tier is pro).
# Without it, pitches queued before a subscription ended kept sending, follow-ups too.
PRO_SQL = "(pc.unlocks_tier = 'pro' OR pc.subscription_tier = 'pro')"

# Autopilot can send when Gmail is connected, or when the creator chose to send through Newcollab
# (services.pitch_relay, for creators without Gmail).
SENDER_SQL = "(g.creator_id IS NOT NULL OR a.send_via = 'newcollab')"

_ACTIVE_JOIN = f"""
    LEFT JOIN polly_autopilot a ON a.creator_id = q.creator_id
    LEFT JOIN polly_gmail_accounts g ON g.creator_id = q.creator_id AND g.revoked_at IS NULL
    JOIN creators pc ON pc.id = q.creator_id AND {PRO_SQL} AND {SENDER_SQL}
"""

# Pitches a creator sent from Gmail in one tap (the first free ones too) get Polly's follow-ups on day 4 and 10
# even without Pro: following up is part of doing the job, and most replies come after a follow-up.
FIRST_PITCHES = "first_pitches"
def first_week_ends(pro_since: Any, now: datetime) -> Optional[datetime]:
    """When a creator is in their first week on Pro: the moment it ends (follow-ups wait until then), else None."""
    if not pro_since:
        return None
    if getattr(pro_since, "tzinfo", None) is None:
        pro_since = pro_since.replace(tzinfo=timezone.utc)
    ends = pro_since + FIRST_WEEK
    return ends if ends > now else None


_FOLLOWUP_JOIN = f"""
    LEFT JOIN polly_autopilot a ON a.creator_id = q.creator_id
    LEFT JOIN polly_gmail_accounts g ON g.creator_id = q.creator_id AND g.revoked_at IS NULL
    JOIN creators pc ON pc.id = q.creator_id AND {SENDER_SQL}
      AND ({PRO_SQL} OR q.pitch_meta->>'origin' = '{FIRST_PITCHES}')
"""


def track_gmail_send(conn, creator_id: int, brand_id: int, brand_name: str, to_email: str, subject: str,
                     body: str, sent: Dict[str, Any], now: Optional[datetime] = None) -> None:
    """A pitch sent from the batch card: log it like an Autopilot send so its follow-ups go out on time,
    in the same Gmail thread."""
    import json as _json

    now = now or utc_now()
    ensure_autopilot_tables(conn)
    cur = _cursor(conn)
    cur.execute(
        """
        INSERT INTO polly_autopilot_queue
          (creator_id, brand_id, brand_name, to_email, subject, body, status, announced_at, sent_at, gmail_id,
           thread_id, message_id, followup_status, followup_due_at, pitch_meta)
        VALUES (%s, %s, %s, %s, %s, %s, 'sent', %s, %s, %s, %s, %s, 'scheduled', %s, %s::jsonb)
        ON CONFLICT (creator_id, brand_id) DO UPDATE
          SET brand_name = EXCLUDED.brand_name, to_email = EXCLUDED.to_email, subject = EXCLUDED.subject,
              body = EXCLUDED.body, status = 'sent', announced_at = EXCLUDED.announced_at, sent_at = EXCLUDED.sent_at,
              gmail_id = EXCLUDED.gmail_id, thread_id = EXCLUDED.thread_id, message_id = EXCLUDED.message_id,
              followup_status = 'scheduled', followup_due_at = EXCLUDED.followup_due_at, followups_sent = 0,
              error = NULL, pitch_meta = EXCLUDED.pitch_meta
          WHERE polly_autopilot_queue.status IN ('draft', 'approved', 'skipped', 'failed')
        """,
        (creator_id, brand_id, brand_name, to_email, subject, body, now, now, (sent or {}).get("gmail_id"),
         (sent or {}).get("thread_id"), (sent or {}).get("message_id"), now + FOLLOWUP_GAPS[0],
         _json.dumps({"origin": FIRST_PITCHES})),
    )
    conn.commit()
    _hold_day4_nudge(conn, creator_id, brand_id, now + NUDGE_HOLD)
    # Polly sends the day-10 follow-up too, so the creator's own day-10 reminder waits as well.
    cur.execute(
        """UPDATE polly_tasks SET snoozed_until = %s
           WHERE creator_id = %s AND brand_id = %s AND type = 'follow_up_due' AND metadata->>'wave' = '10'
             AND status IN ('pending', 'in_progress')""",
        (now + timedelta(days=11), creator_id, brand_id),
    )
    conn.commit()


def auto_approve_due(conn, now: Optional[datetime] = None) -> int:
    """Drafts nobody skipped within AUTO_APPROVE_AFTER get scheduled like a manual OK."""
    now = now or utc_now()
    rows = _due(conn, f"""
        SELECT q.creator_id, ARRAY_AGG(q.id ORDER BY q.id) AS ids
        FROM polly_autopilot_queue q {_ACTIVE_JOIN}
        WHERE q.status = 'draft' AND q.created_at <= %s AND COALESCE(a.enabled, TRUE)
        GROUP BY q.creator_id
    """, (now - AUTO_APPROVE_AFTER,))
    return sum(len(approve(conn, r["creator_id"], list(r["ids"]), now=now)) for r in rows)


def fill_candidates(conn, now: Optional[datetime] = None, limit: int = 20) -> List[Dict[str, Any]]:
    """Enabled creators with Gmail whose pipeline is short of a week's worth, least recently filled first."""
    ensure_autopilot_tables(conn)
    now = now or utc_now()
    rows = _due(conn, """
        SELECT a.creator_id, a.monthly_target, a.fill_blocked
        FROM polly_autopilot a
        LEFT JOIN polly_gmail_accounts g ON g.creator_id = a.creator_id AND g.revoked_at IS NULL
        JOIN creators pc ON pc.id = a.creator_id AND """ + PRO_SQL + " AND " + SENDER_SQL + """
        WHERE a.enabled AND (a.filled_at IS NULL OR a.filled_at <= %s)
        ORDER BY a.filled_at NULLS FIRST
        LIMIT %s
    """, (now - AUTO_FILL_EVERY, limit))
    out = []
    for row in rows:
        row["monthly_target"] = effective_target(row["monthly_target"])
        need = refill_size(month_counts(conn, row["creator_id"]), row["monthly_target"])
        if need > 0:
            out.append({**row, "need": need})
        else:
            mark_filled(conn, row["creator_id"], now, None)
    return out


def claim_fill(conn, creator_id: int, now: datetime) -> bool:
    """Atomically take this creator's fill turn, so the 5-minute fill cron and the alerts run never draft the
    same creator at once. False when another run already has it."""
    cur = conn.cursor()
    cur.execute("""
        UPDATE polly_autopilot SET filled_at = %s
        WHERE creator_id = %s AND (filled_at IS NULL OR filled_at <= %s)
        RETURNING creator_id
    """, (now, creator_id, now - AUTO_FILL_EVERY))
    ok = cur.fetchone() is not None
    conn.commit()
    return ok


def claim_unannounced_drafts(conn, creator_id: int, now: datetime) -> List[str]:
    """Brand names of queued pitches the creator hasn't been told about yet, marked as told."""
    cur = _cursor(conn)
    cur.execute(
        """
        UPDATE polly_autopilot_queue SET announced_at = %s
        WHERE creator_id = %s AND status IN ('draft', 'approved') AND announced_at IS NULL
        RETURNING brand_name, scheduled_for
        """,
        (now, creator_id),
    )
    rows = sorted(cur.fetchall(), key=lambda r: r["scheduled_for"] or now)
    names = [r["brand_name"] or "a brand" for r in rows]
    conn.commit()
    return names


def mark_filled(conn, creator_id: int, now: datetime, blocked: Optional[str]) -> None:
    cur = _cursor(conn)
    cur.execute(
        "UPDATE polly_autopilot SET filled_at = %s, fill_blocked = %s WHERE creator_id = %s",
        (now, blocked, creator_id),
    )
    conn.commit()


def run_autopilot(
    conn,
    now: Optional[datetime] = None,
    limit: int = 40,
    send_fn: Optional[Callable] = None,
    headsup_fn: Optional[Callable] = None,
    note_fn: Optional[Callable] = None,
    daily_fn: Optional[Callable] = None,
    verify_fn: Optional[Callable] = None,
) -> Dict[str, int]:
    """Cron: send due pitches, warn a day before follow-ups, then send the follow-ups.

    Each creator gets one Polly message a day (the daily line), rewritten as the day's sends go out.
    """
    from services.pitch_relay import send_for_creator
    from services.polly_gmail import GmailError, ensure_gmail_table
    from services.polly_tracker import add_event, record_pitch_sent

    ensure_autopilot_tables(conn)
    ensure_gmail_table(conn)
    now = now or utc_now()
    send = send_fn or send_for_creator
    if verify_fn is None:
        from services.contact_repair import ensure_deliverable as verify_fn
    headsup = headsup_fn or _default_headsup_email
    note = note_fn or post_thread_note
    daily = daily_fn or post_daily_line
    touched: Dict[int, List[Dict[str, Any]]] = {}
    out = {"approved": auto_approve_due(conn, now), "pitches": 0, "headsups": 0, "followups": 0,
           "skipped": 0, "failed": 0}
    try:
        out["pulled_forward"] = pull_forward_all(conn, now)
    except Exception as err:
        print(f"[Polly autopilot] pull forward skipped: {err}")
        try:
            conn.rollback()
        except Exception:
            pass

    quality_noted: set = set()
    pitches = _due(conn, f"""
        SELECT DISTINCT ON (q.creator_id) q.*, a.followups
        FROM polly_autopilot_queue q {_ACTIVE_JOIN}
        WHERE q.status = 'approved' AND q.scheduled_for <= %s AND COALESCE(a.enabled, TRUE)
          AND (SELECT COUNT(*) FROM polly_autopilot_queue s
               WHERE s.creator_id = q.creator_id AND s.sent_at >= %s) < %s
        ORDER BY q.creator_id, q.scheduled_for
        LIMIT %s
    """, (now, now - timedelta(hours=24), MAX_SENDS_PER_DAY, limit))
    for item in pitches:
        cid, bid, name = item["creator_id"], item["brand_id"], item.get("brand_name") or "the brand"
        resend = item.get("error") == RESEND_AFTER_BOUNCE
        if _already_pitched(conn, cid, bid) and not resend:
            _set(conn, item["id"], status="skipped", error="already_pitched")
            out["skipped"] += 1
            continue
        # One gate for every send (services.deliverability): live domain, verified inbox, never fail open.
        from services.deliverability import MAX_DEFERS, defer_count, gate
        check = gate(conn, bid, item["to_email"], creator_id=cid, verify_fn=verify_fn)
        if check.get("defer"):
            tries = defer_count(item.get("error")) + 1
            if tries <= MAX_DEFERS:
                _set(conn, item["id"], scheduled_for=now + timedelta(hours=20), error=f"verify_pending:{tries}")
                out.setdefault("deferred", 0)
                out["deferred"] += 1
                continue
            check = {**check, "send": False, "email": None}
        if not check.get("send"):
            _set(conn, item["id"], status="skipped", error=f"undeliverable:{check.get('reason') or 'unknown'}"[:120])
            note(conn, cid, f"I skipped **{name}**: I couldn't confirm a working inbox for them, and I don't send "
                            "pitches that would bounce from your Gmail. I'll line up a different brand.", [])
            out["skipped"] += 1
            continue
        if check.get("changed") and check.get("email") and check["email"] != (item.get("to_email") or "").lower():
            _set(conn, item["id"], to_email=check["email"])
            item["to_email"] = check["email"]
        # Content gate (services.send_quality): nothing broken reaches a brand. Mechanical fixes are applied;
        # anything else holds the pitch and tells the creator what to change (once per run).
        quality = _quality_check(conn, item)
        off_niche = [h for h in quality["holds"] if h.startswith(("off_niche:", "brand_mismatch:"))]
        if off_niche:
            # Wrong niche for this creator (matching guard): skip quietly, nothing for them to fix.
            _set(conn, item["id"], status="skipped", error=off_niche[0][:120])
            out.setdefault("off_niche", 0)
            out["off_niche"] += 1
            continue
        if quality["holds"]:
            _set(conn, item["id"], status="skipped", error=("quality:" + ",".join(quality["holds"]))[:300])
            if cid not in quality_noted:
                quality_noted.add(cid)
                from services.send_quality import explain
                note(conn, cid, f"I held your pitch to **{name}** instead of sending it: {explain(quality['holds'])}. "
                                "Brands only see pitches that read right, so fix it in **Autopilot settings** "
                                "(your template) and I'll carry on with the next brands.", [])
            out.setdefault("held", 0)
            out["held"] += 1
            continue
        if quality["fixes"]:
            item["subject"], item["body"] = quality["subject"], quality["body"]
            _set(conn, item["id"], subject=item["subject"])
        try:
            from services.kit_guard import with_kit
            from services.kit_view_tracking import track_kit_links
            # Every pitch carries the creator's kit: the only way we see a brand looking at them.
            item["body"] = track_kit_links(with_kit(conn, cid, item.get("body") or ""), cid, bid)
            sent = send(conn, cid, item["to_email"], item["subject"], item["body"],
                        from_name=_creator_names(conn, cid)["full"])
        except GmailError as err:
            _set(conn, item["id"], error=str(err)[:300], **({} if err.revoked else {"status": "failed"}))
            if err.revoked:
                if "no Gmail inbox" in str(err):
                    from services.pitch_relay import relay_available
                    if relay_available():
                        # School and work Google accounts often have no Gmail: offer the no-Gmail sender so a
                        # trial or Pro creator isn't stuck with nothing going out (Nov 2026).
                        note(conn, cid, "I can't send from that Google account: it has no Gmail inbox (it was "
                                        "made with a non-Gmail address). Reconnect with a Gmail address, or tap "
                                        "**Send without Gmail**: I send as you via Newcollab and brands reply to "
                                        "your own inbox.",
                             [{"id": "autopilot", "label": "Send without Gmail", "action": "autopilot"}])
                    else:
                        note(conn, cid, "I can't send from that Google account: it has no Gmail inbox (it was "
                                        "made with a non-Gmail address). Reconnect **Autopilot** with a Gmail "
                                        "address and I'll send your waiting pitches.", [])
                else:
                    note(conn, cid, "I couldn't send from your Gmail: access was removed. Reconnect it in "
                                    "**Autopilot** and I'll pick up where I left off.", [])
            out["failed"] += 1
            continue
        follows = item.get("followups") if item.get("followups") is not None else DEFAULT_FOLLOWUPS
        # Store what actually went out (kit link + brand ref token added at send), not the queued draft.
        _set(conn, item["id"], status="sent", sent_at=now, gmail_id=sent.get("gmail_id"),
             thread_id=sent.get("thread_id"), message_id=sent.get("message_id"), error=None, body=item["body"],
             **({"followup_status": "scheduled", "followup_due_at": now + FOLLOWUP_GAPS[0]} if follows else {}))
        record_pitch_sent(conn, cid, {"id": bid, "name": name}, drafted=False)
        from services.gig_autopilot import mark_applied
        mark_applied(conn, cid, item.get("pitch_meta"))
        if follows:
            _hold_day4_nudge(conn, cid, bid, now + NUDGE_HOLD)
        touched.setdefault(cid, []).append({"id": bid, "name": name})
        out["pitches"] += 1

    warn = _due(conn, f"""
        SELECT q.*, pc.subscription_started_at AS pro_since FROM polly_autopilot_queue q {_FOLLOWUP_JOIN}
        WHERE q.followup_status = 'scheduled' AND q.followup_due_at - %s <= %s AND COALESCE(a.enabled, TRUE)
        LIMIT %s
    """, (HEADSUP_BEFORE, now, limit))
    warned: Dict[int, List[Dict[str, Any]]] = {}
    for item in warn:
        cid, bid, name = item["creator_id"], item["brand_id"], item.get("brand_name") or "the brand"
        if _brand_closed(conn, cid, bid, item.get("sent_at")):
            _set(conn, item["id"], followup_status="cancelled")
            continue
        quiet_until = first_week_ends(item.get("pro_since"), now)
        if quiet_until:
            _set(conn, item["id"], followup_due_at=quiet_until)
            out["followups_held_first_week"] = out.get("followups_held_first_week", 0) + 1
            continue
        _set(conn, item["id"], followup_status="headsup", headsup_at=now,
             followup_due_at=max(item["followup_due_at"], now + HEADSUP_MIN_NOTICE))
        warned.setdefault(cid, []).append({"brand_id": bid, "brand_name": name})
        touched.setdefault(cid, [])
        out["headsups"] += 1
    for cid, brands in warned.items():
        try:
            headsup(conn, cid, brands)
        except Exception as err:
            print(f"[Polly autopilot] heads-up email skipped: {err}")
            conn.rollback()

    follow = _due(conn, f"""
        SELECT q.*, a.followups FROM polly_autopilot_queue q {_FOLLOWUP_JOIN}
        WHERE q.followup_status = 'headsup' AND q.followup_due_at <= %s AND COALESCE(a.enabled, TRUE)
        LIMIT %s
    """, (now, limit))
    for item in follow:
        cid, bid, name = item["creator_id"], item["brand_id"], item.get("brand_name") or "the brand"
        last_ours = item.get("followup_sent_at") or item.get("sent_at")
        if _brand_closed(conn, cid, bid, item.get("sent_at")) or _followed_up_by_hand(conn, cid, bid, last_ours):
            _set(conn, item["id"], followup_status="cancelled")
            continue
        # Follow-ups re-check the inbox: a follow-up to a dead address just bounces again in the creator's Gmail.
        from services.deliverability import gate
        fu_check = gate(conn, bid, item["to_email"], creator_id=cid, verify_fn=verify_fn)
        if not fu_check.get("send"):
            if fu_check.get("defer"):
                _set(conn, item["id"], followup_due_at=now + timedelta(hours=20))
                continue
            _set(conn, item["id"], followup_status="cancelled", error=f"undeliverable:{fu_check.get('reason')}"[:120])
            out["skipped"] += 1
            continue
        if fu_check.get("changed") and fu_check.get("email") != (item.get("to_email") or "").lower():
            # The thread went to an inbox that no longer works: send a fresh pitch to the verified one instead.
            _set(conn, item["id"], followup_status="cancelled")
            requeue_after_bounce(conn, cid, bid, fu_check["email"], now=now)
            out["skipped"] += 1
            continue
        wave = int(item.get("followups_sent") or 0) + 1
        names = _creator_names(conn, cid)
        meta = item.get("pitch_meta") if isinstance(item.get("pitch_meta"), dict) else {}
        if meta.get("writer") == "v2":
            from services.pitch_writer import compose_followup_v2
            mail = compose_followup_v2(names["first"], name, item["subject"], wave, meta=meta,
                                       paid=bool(re.search(r"(?im)^rate:", item.get("body") or "")))
        else:
            mail = compose_followup(names["first"], name, item["subject"], wave=wave)
        try:
            try:
                send(conn, cid, item["to_email"], mail["subject"], mail["body"], from_name=names["full"],
                     thread_id=item.get("thread_id") or "", in_reply_to=item.get("message_id") or "")
            except GmailError as err:
                # The original thread is gone from their Gmail (deleted / archived away): Gmail answers "Requested
                # entity was not found". Send it as a fresh message rather than retrying the dead thread forever.
                if item.get("thread_id") and "not found" in str(err).lower() and not err.revoked:
                    send(conn, cid, item["to_email"], mail["subject"], mail["body"], from_name=names["full"])
                else:
                    raise
        except GmailError as err:
            if err.revoked:  # reconnecting Gmail picks these back up
                _set(conn, item["id"], error=str(err)[:300], followup_due_at=now + timedelta(hours=20))
                out["failed"] += 1
                continue
            m = _FU_FAIL_RE.match(item.get("error") or "")
            fails = (int(m.group(1)) if m else 0) + 1
            fields: Dict[str, Any] = {"error": f"followup_failed:{fails} {err}"[:300]}
            if fails >= FOLLOWUP_MAX_FAILS:
                fields["followup_status"] = "cancelled"
            else:
                fields["followup_due_at"] = now + timedelta(hours=20)
            _set(conn, item["id"], **fields)
            out["failed"] += 1
            continue
        allowed = item.get("followups") if item.get("followups") is not None else DEFAULT_FOLLOWUPS
        if wave < min(int(allowed), len(FOLLOWUP_GAPS)):
            _set(conn, item["id"], followup_status="scheduled", followup_due_at=now + FOLLOWUP_GAPS[wave],
                 followup_sent_at=now, followups_sent=wave, error=None)
        else:
            _set(conn, item["id"], followup_status="sent", followup_sent_at=now, followups_sent=wave, error=None)
        if wave == 1:
            _close_day4_task(conn, cid, bid)
        add_event(conn, cid, "pitch_sent", f"Follow-up sent · {name}", brand_id=bid,
                  polly_notes="Sent by Polly Autopilot in the same Gmail thread.")
        touched.setdefault(cid, [])
        out["followups"] += 1
    for cid, pitched in touched.items():
        try:
            daily(conn, cid, now, pitched=pitched)
        except Exception as err:
            print(f"[Polly autopilot] daily line skipped creator={cid}: {err}")
            conn.rollback()
    return out


_SETTABLE = {"status", "sent_at", "gmail_id", "thread_id", "message_id", "error", "followup_status",
             "followup_due_at", "headsup_at", "followup_sent_at", "followups_sent", "to_email", "scheduled_for",
             "body", "subject"}

RESEND_AFTER_BOUNCE = "resend_after_bounce"


def requeue_after_bounce(conn, creator_id: int, brand_id: int, new_email: str, now: Optional[datetime] = None) -> bool:
    """An autopilot pitch bounced and we found a verified inbox: send the same pitch there on the next run."""
    ensure_autopilot_tables(conn)
    cur = _cursor(conn)
    cur.execute(
        """SELECT id FROM polly_autopilot_queue
           WHERE creator_id = %s AND brand_id = %s AND status = 'sent' AND LOWER(to_email) <> LOWER(%s)""",
        (creator_id, brand_id, new_email),
    )
    row = cur.fetchone()
    if not row:
        return False
    _set(conn, row["id"], to_email=new_email, status="approved", scheduled_for=now or utc_now(), sent_at=None,
         gmail_id=None, thread_id=None, message_id=None, error=RESEND_AFTER_BOUNCE, followup_status=None,
         followup_due_at=None, headsup_at=None, followup_sent_at=None, followups_sent=0)
    return True


def last_sent_to(conn, creator_id: int, brand_id: int) -> Optional[str]:
    """The inbox autopilot last pitched for this brand, if it did."""
    try:
        cur = _cursor(conn)
        cur.execute(
            """SELECT to_email FROM polly_autopilot_queue WHERE creator_id = %s AND brand_id = %s AND sent_at IS NOT NULL
               ORDER BY sent_at DESC LIMIT 1""",
            (creator_id, brand_id),
        )
        row = cur.fetchone()
        return row["to_email"] if row else None
    except Exception:
        conn.rollback()
        return None


def _set(conn, item_id: int, **fields) -> None:
    cols = [k for k in fields if k in _SETTABLE]
    if not cols:
        return
    cur = _cursor(conn)
    cur.execute(
        f"UPDATE polly_autopilot_queue SET {', '.join(f'{c} = %s' for c in cols)} WHERE id = %s",
        tuple(fields[c] for c in cols) + (item_id,),
    )
    conn.commit()
