"""Polly task tracker — lifecycle intents, tasks, timeline, nudges.

Integer IDs (creators.id / pr_brands.id). Does not invent brands.
"""

from __future__ import annotations
from services.db_ddl import ensure_index

import json
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from psycopg2.extras import Json, RealDictCursor


TASK_TYPES = (
    "pitch_sent",
    "follow_up_due",
    "brand_replied",
    "reply_needed",
    "pr_shipped",
    "pr_received",
    "content_due",
    "content_posted",
    "paid_pitch_sent",
    "retainer_active",
    "portfolio_incomplete",
    "bio_needs_update",
    "ratecard_missing",
    "idle_re_engage",
    "campaign_applied",
)

OPEN_STATUSES = ("pending", "in_progress")
REPLY_CHECK_AFTER = timedelta(hours=24)
CLOSED_STATUSES = ("completed", "dropped", "snoozed")

LIFECYCLE_INTENTS = (
    "pitch_sent",
    "brand_replied_interested",
    "brand_replied_rejected",
    "brand_replied_question",
    "pr_shipped",
    "pr_received",
    "content_posted",
    "offer_paid_deal",
    "payment_received",
    "portfolio_published",
    "ask_for_brands",
    "ask_for_help",
    "email_bounced",
    "pitch_not_sent",
    "still_quiet",
    "casual_chat",
    "no_action",
)

EVENT_ICONS = {
    "pitch_sent": "📤",
    "pitch_drafted": "📤",
    "follow_up_due": "🔔",
    "follow_up_nudge": "🔔",
    "brand_replied_interested": "🟢",
    "brand_replied_rejected": "🔴",
    "brand_replied_question": "🟡",
    "pr_shipped": "📦",
    "pr_received": "📬",
    "content_due": "⏰",
    "content_posted": "🎥",
    "metrics_updated": "📊",
    "paid_pitch_sent": "💰",
    "retainer_active": "⭐",
    "portfolio_viewed": "👀",
    "email_bounced": "📭",
    "creator_replied": "✉️",
    "pitch_not_sent": "📝",
    "polly_nudge_sent": "💬",
    "milestone": "🎉",
    "dropped": "⚪",
    "campaign_applied": "🎁",
    "paid_ask_drafted": "💸",
    "ad_usage_asked": "💸",
}

NUDGE_COPY = {
    "checkin_24h": (
        "Got any reply from **{brand}** since you contacted them? "
        "Tap what happened and I'll take the next step."
    ),
    "follow_up_d4": (
        "Quick pulse on **{brand}** — it's been a few days. "
        "Any reply, a bounce, or still quiet? Tap what happened and I'll take the next step."
    ),
    "follow_up_d10": (
        "Ok last one for **{brand}**. Day 10, still quiet. I'd send one more nudge "
        "with a fresh piece of content attached — brands respond to new value. "
        "Try it, or shall we move on?"
    ),
    "follow_up_d14": (
        "**{brand}** stayed quiet. That's on them, not you. I'm marking it dropped "
        "and we can line up brands that are actually recruiting. Want me to pull them?"
    ),
    "reply_needed": (
        "Quick nudge — **{brand}** replied and speed matters here. Brands cool off fast. "
        "Want me to help you craft the reply?"
    ),
    "reply_interested": (
        "**{brand}** is interested. Did you reply yet? Send your address and put a usage rate on the table "
        "while they're keen. Interested brands go cold in a few days."
    ),
    "pr_shipped": (
        "Did your **{brand}** box arrive yet? Just tracking — if it's been a week+ "
        "and nothing, we might need to chase them for tracking info."
    ),
    "content_due": (
        "**{brand}** PR's been at yours 2 weeks. Time to film — brands do check. "
        "Even a quick 15s GRWM keeps you in good standing. What's blocking you?"
    ),
}

NUDGE_CHIPS = {
    "checkin_24h": [
        {"id": "checkin_quiet", "label": "Still quiet", "action": "task_act"},
        {"id": "checkin_replied", "label": "I heard back", "action": "task_act"},
        {"id": "checkin_bounced", "label": "Email bounced", "action": "task_act"},
        {"id": "checkin_passed", "label": "They passed", "action": "task_act"},
        {"id": "checkin_not_sent", "label": "I never sent it", "action": "task_act"},
    ],
    "follow_up_d4": [
        {"id": "checkin_quiet", "label": "Still quiet — draft follow-up", "action": "task_act"},
        {"id": "checkin_replied", "label": "I heard back", "action": "task_act"},
        {"id": "checkin_bounced", "label": "Email bounced", "action": "task_act"},
        {"id": "checkin_passed", "label": "They passed", "action": "task_act"},
        {"id": "checkin_not_sent", "label": "I never sent it", "action": "task_act"},
    ],
    "follow_up_d10": [
        {"id": "draft_followup", "label": "Draft final nudge", "action": "generate_pitch", "is_followup": True},
        {"id": "move_on", "label": "Move on to next brand", "action": "task_act"},
    ],
    "follow_up_d14": [
        {"id": "line_up", "label": "Yes, line them up", "action": "suggest_brands"},
        {"id": "line_up_more", "label": "Show me more options", "action": "suggest_brands"},
    ],
    "reply_needed": [
        {"id": "help_reply", "label": "Help me reply", "action": "chat"},
        {"id": "snooze_24h", "label": "I got it, hang on", "action": "task_act"},
    ],
    "reply_interested": [
        {"id": "paid_reply", "label": "Write my reply", "action": "paid_reply"},
        {"id": "reply_sent", "label": "I already replied", "action": "task_act"},
    ],
    "pr_shipped": [
        {"id": "pr_arrived", "label": "Yes arrived", "action": "task_act"},
        {"id": "pr_not_yet", "label": "Not yet", "action": "task_act"},
        {"id": "pr_nothing", "label": "Nothing at all", "action": "task_act"},
    ],
    "content_due": [
        {"id": "need_idea", "label": "Need content idea", "action": "chat"},
        {"id": "filming_weekend", "label": "Filming this weekend", "action": "task_act"},
        {"id": "ran_out", "label": "Ran out of time", "action": "task_act"},
    ],
}

_PITCH_SENT = re.compile(
    r"\b(sent it|i('ve| have) sent|just sent|fired it off|email sent|"
    r"got it out|that's it|ok done|done zo)\b|^(done|sent)[\s!.]*$",
    re.I,
)
_NOT_SENT = re.compile(
    r"\b(never sent|didn'?t send|did not send|haven'?t sent|not actually sent|"
    r"i never sent|not sent)\b",
    re.I,
)
_BOUNCE = re.compile(
    r"\b(bounced|bounce back|undelivered|wrong (email|inbox)|invalid email)\b",
    re.I,
)
_STILL_QUIET = re.compile(
    r"\b(still quiet|no reply yet|nothing back|radio silence|they('ve| have)? gone quiet)\b",
    re.I,
)
_INTERESTED = re.compile(
    r"\b(said yes|they'?re in|interested|wants? to send( pr)?|positive reply|"
    r"they want to (collab|move forward)|sending pr)\b",
    re.I,
)
_REJECTED = re.compile(
    r"\b(said no|not interested|rejected|they passed|not right now|they declined)\b",
    re.I,
)
_QUESTION = re.compile(
    r"\b(asked me|want to know|need more info|replied with questions|asked about)\b",
    re.I,
)
_SHIPPED = re.compile(r"\b(shipped|tracking|on the way|shipping now)\b", re.I)
_RECEIVED = re.compile(
    r"\b(arrived|got (the )?box|box is here|product arrived|just landed|pr (is )?here)\b",
    re.I,
)
_POSTED = re.compile(
    r"\b(posted it|video is live|just went up|content is out|here'?s the link)\b",
    re.I,
)
_PAID_PITCH = re.compile(
    r"\b(pitch( them)? paid|ready to charge|ask (them )?for money)\b",
    re.I,
)
_PAYMENT = re.compile(r"\b(got paid|money landed|invoice paid|payment came)\b", re.I)
_KIT = re.compile(r"\b(kit is live|portfolio published|finished my kit|published my kit)\b", re.I)
_ASK_BRANDS = re.compile(
    r"\b(any new brands|who should i pitch|line up brands|what brands should i|"
    r"more brands|show me more|another brand|next brand)\b",
    re.I,
)
_ASK_HELP = re.compile(r"\b(how do i|help me with|any advice on|what should i do about)\b", re.I)
_CASUAL = re.compile(r"^(hi|hey|hello|morning|yo|how are you)[\s!.]*$", re.I)


def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


_TRACKER_TABLES_READY = False


def ensure_tracker_tables(cursor, conn) -> None:
    """DDL once per process; every tracker call goes through _cursor()."""
    global _TRACKER_TABLES_READY
    if _TRACKER_TABLES_READY:
        return
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS polly_tasks (
            id SERIAL PRIMARY KEY,
            creator_id INTEGER NOT NULL,
            brand_id INTEGER,
            parent_task_id INTEGER,
            type TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            priority INTEGER NOT NULL DEFAULT 3,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            due_at TIMESTAMPTZ,
            completed_at TIMESTAMPTZ,
            snoozed_until TIMESTAMPTZ,
            outcome TEXT,
            metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
            polly_last_nudge_at TIMESTAMPTZ,
            polly_nudge_count INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS polly_timeline_events (
            id SERIAL PRIMARY KEY,
            creator_id INTEGER NOT NULL,
            brand_id INTEGER,
            task_id INTEGER,
            event_type TEXT NOT NULL,
            event_label TEXT NOT NULL,
            event_icon TEXT,
            event_data JSONB NOT NULL DEFAULT '{}'::jsonb,
            polly_notes TEXT,
            occurred_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS polly_intent_logs (
            id SERIAL PRIMARY KEY,
            creator_id INTEGER NOT NULL,
            user_message TEXT NOT NULL,
            detected_intent TEXT NOT NULL,
            detected_brand_id INTEGER,
            confidence DOUBLE PRECISION NOT NULL DEFAULT 0,
            action_taken TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    ensure_index(cursor, "CREATE INDEX IF NOT EXISTS idx_polly_tasks_creator_status ON polly_tasks (creator_id, status)")
    ensure_index(cursor, "CREATE INDEX IF NOT EXISTS idx_polly_timeline_creator ON polly_timeline_events (creator_id, occurred_at DESC)")
    conn.commit()
    _TRACKER_TABLES_READY = True


def _int(val) -> Optional[int]:
    try:
        n = int(val)
        return n if n else None
    except (TypeError, ValueError):
        return None


def lookup_brand(conn, brand_id: Any = None, name: Optional[str] = None) -> Optional[Dict[str, Any]]:
    cur = _cursor(conn)
    bid = _int(brand_id)
    if bid:
        cur.execute(
            "SELECT id, brand_name AS name, logo_url, category, slug FROM pr_brands WHERE id = %s",
            (bid,),
        )
        row = cur.fetchone()
        if row:
            return dict(row)
    needle = (name or "").strip()
    if needle:
        cur.execute(
            """
            SELECT id, brand_name AS name, logo_url, category, slug
            FROM pr_brands
            WHERE LOWER(brand_name) = LOWER(%s)
               OR brand_name ILIKE %s
            ORDER BY CASE WHEN LOWER(brand_name) = LOWER(%s) THEN 0 ELSE 1 END, id
            LIMIT 1
            """,
            (needle, f"%{needle}%", needle),
        )
        row = cur.fetchone()
        if row:
            return dict(row)
    return None


def brand_from_notes(notes: Optional[Dict] = None) -> Optional[Dict[str, Any]]:
    notes = notes or {}
    ids = list(notes.get("pitched_brand_ids") or [])
    names = list(notes.get("pitched_brand_names") or [])
    if not ids and not names:
        return None
    bid = ids[-1] if ids else None
    name = names[-1] if names else None
    return {"id": bid, "brand_id": bid, "name": name, "brand_name": name}


def backfill_from_notes(conn, creator_id: int, notes: Optional[Dict] = None) -> int:
    """Create tracker rows for pitches Polly already marked in notes."""
    notes = notes or {}
    ids = list(notes.get("pitched_brand_ids") or [])
    names = list(notes.get("pitched_brand_names") or [])
    added = 0
    for i, raw_id in enumerate(ids):
        bid = _int(raw_id)
        if not bid:
            continue
        name = names[i] if i < len(names) else None
        open_f = _open_tasks(conn, creator_id, ["follow_up_due", "pitch_sent"], bid)
        if open_f:
            continue
        cur = _cursor(conn)
        cur.execute(
            "SELECT id FROM polly_tasks WHERE creator_id = %s AND brand_id = %s LIMIT 1",
            (creator_id, bid),
        )
        if cur.fetchone():
            continue
        record_pitch_sent(
            conn, creator_id,
            {"id": bid, "name": name or f"Brand {bid}"},
            drafted=False,
        )
        added += 1
    return added


def match_brand_name(text: str, brands: Optional[List[Dict]] = None) -> Optional[Dict[str, Any]]:
    low = (text or "").lower()
    best = None
    best_len = 0
    for brand in brands or []:
        name = str(brand.get("name") or brand.get("brand_name") or "").strip()
        if len(name) < 2:
            continue
        if name.lower() in low and len(name) > best_len:
            best = brand
            best_len = len(name)
    return best


def classify_lifecycle_heuristic(
    text: str,
    brands: Optional[List[Dict]] = None,
    last_pitch: Optional[Dict] = None,
) -> Dict[str, Any]:
    raw = (text or "").strip()
    brand = match_brand_name(raw, brands) or (last_pitch if last_pitch else None)
    brand_name = (brand or {}).get("name") or (brand or {}).get("brand_name")
    brand_id = _int((brand or {}).get("id") or (brand or {}).get("brand_id"))

    def hit(intent: str, confidence: float) -> Dict[str, Any]:
        return {
            "intent": intent,
            "brand": brand_name,
            "brand_id": brand_id,
            "confidence": confidence,
            "reasoning": "heuristic",
        }

    if _CASUAL.match(raw):
        return hit("casual_chat", 0.9)
    if _REJECTED.search(raw):
        return hit("brand_replied_rejected", 0.86)
    if _INTERESTED.search(raw):
        return hit("brand_replied_interested", 0.86)
    if _QUESTION.search(raw):
        return hit("brand_replied_question", 0.8)
    if _RECEIVED.search(raw):
        return hit("pr_received", 0.85)
    if _SHIPPED.search(raw):
        return hit("pr_shipped", 0.82)
    if _POSTED.search(raw):
        return hit("content_posted", 0.84)
    if _PAYMENT.search(raw):
        return hit("payment_received", 0.88)
    if _PAID_PITCH.search(raw):
        return hit("offer_paid_deal", 0.8)
    if _KIT.search(raw):
        return hit("portfolio_published", 0.85)
    if _ASK_BRANDS.search(raw):
        return hit("ask_for_brands", 0.9)
    if _ASK_HELP.search(raw):
        return hit("ask_for_help", 0.75)
    if _NOT_SENT.search(raw):
        return hit("pitch_not_sent", 0.9 if brand else 0.78)
    if _BOUNCE.search(raw):
        return hit("email_bounced", 0.88 if brand else 0.75)
    if _STILL_QUIET.search(raw):
        return hit("still_quiet", 0.82 if brand else 0.7)
    if _PITCH_SENT.search(raw):
        return hit("pitch_sent", 0.84 if brand else 0.7)
    return hit("no_action", 0.4)


def _portfolio_views(context: Optional[Dict] = None) -> List[Dict]:
    context = context or {}
    recent = context.get("recent_timeline") or []
    return [e for e in recent if (e.get("event_type") or "") == "portfolio_viewed"]


def _due_note(task: Dict) -> str:
    """', due Nov 26, not yet' for a task that isn't due: a day-4 follow-up created at send time read as 'due'
    (Nov 2026: 'three follow-ups due… let's get those sent out' minutes after the pitches went out)."""
    raw = task.get("due_at")
    due = None
    if isinstance(raw, datetime):
        due = raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
    elif isinstance(raw, str) and raw:
        try:
            due = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            due = due if due.tzinfo else due.replace(tzinfo=timezone.utc)
        except ValueError:
            due = None
    if not due:
        return ""
    label = f"{due.strftime('%b')} {due.day}"
    return f", due {label}" if due <= utc_now() else f", due {label}, not yet: don't call it due"


# Plain words for task types in Polly's context. Dec 2026: raw codes ("pr_shipped") reached a creator in a reply,
# and tap-logged states were told back to her as things the brand had done.
_TASK_WORDS = {
    "checkin_24h": "check-in due",
    "follow_up_d4": "follow-up due",
    "follow_up_d10": "last follow-up due",
    "follow_up_d14": "going quiet",
    "follow_up_due": "follow-up due",
    "pitch_sent": "pitch sent, no reply logged",
    "reply_needed": "creator logged a reply to answer",
    "reply_interested": "creator logged they're interested",
    "pr_shipped": "creator logged it's shipping",
    "content_due": "creator logged it arrived, video to post",
    "payment_due": "payment to chase",
}


def _task_words(t: Dict) -> str:
    kind = str(t.get("type") or "")
    return _TASK_WORDS.get(kind) or kind.replace("_", " ")


LOGGED_BY_CREATOR_RULE = (
    "Every reply, offer, shipment, arrival, post or payment above was LOGGED BY THE CREATOR (a tap or a message). "
    "Newcollab never sees their inbox or the brand's emails. Say \"you marked…\" or \"you told me…\", never "
    "\"<brand> emailed you\", \"<brand> accepted your rate\" or \"<brand> shipped\". If the creator says it "
    "didn't happen, believe them and offer to fix the record. Never show these task names or any code."
)


def session_context_text(context: Optional[Dict] = None) -> str:
    context = context or {}
    bits = []
    views = _portfolio_views(context)
    if views:
        bits.append(
            "KIT VIEWS (hot — follow up, do not ignore): "
            + "; ".join(
                f"{e.get('brand_name') or e.get('event_label') or 'a brand'} opened the kit"
                for e in views[:4]
            )
        )
    due = context.get("due_soon") or []
    active = context.get("active_tasks") or []
    if due:
        bits.append("Due in 24h: " + "; ".join(
            f"{_task_words(t)} {t.get('brand_name') or ''}".strip() for t in due[:5]
        ))
    if active:
        bits.append("Open tasks: " + "; ".join(
            f"{_task_words(t)}: {t.get('brand_name') or ''} ({t.get('status')}{_due_note(t)})"
            for t in active[:8]
        ))
    recent = context.get("recent_timeline") or []
    if recent:
        bits.append("Recent: " + "; ".join(
            f"{e.get('event_label')}" for e in recent[:6]
        ))
        on_record = replies_on_record_text(recent)
        if on_record:
            bits.append(on_record)
    pain = context.get("active_pain")
    if isinstance(pain, dict) and pain.get("code"):
        bits.insert(
            0,
            "ACTIVE PAIN: "
            f"{pain.get('label') or pain.get('code')} — fix: {pain.get('fix_label') or pain.get('fix')}. "
            "Do not ignore this to spray new brands.",
        )
    due_check = context.get("checkin_due")
    if isinstance(due_check, dict) and due_check.get("brand_name"):
        from services.polly_pain import checkin_ask
        bits.insert(
            0,
            f"CHECK-IN DUE: {checkin_ask(due_check.get('brand_name'))} "
            "(replied / quiet / bounced / passed / never sent). Do not assume it was sent. "
            "Do not draft a follow-up unless they ask or the day-4 deadline has hit.",
        )
    if not bits:
        return "No open brand relationships yet."
    return ("TASK TRACKER (real state — reference these, do not invent):\n" + "\n".join(f"- {b}" for b in bits)
            + "\n" + LOGGED_BY_CREATOR_RULE)


def _cursor(conn):
    cur = conn.cursor(cursor_factory=RealDictCursor)
    ensure_tracker_tables(cur, conn)
    return cur


def log_intent(conn, creator_id: int, message: str, parsed: Dict, action: str = "") -> None:
    cur = _cursor(conn)
    cur.execute(
        """
        INSERT INTO polly_intent_logs
            (creator_id, user_message, detected_intent, detected_brand_id, confidence, action_taken)
        VALUES (%s, %s, %s, %s, %s, %s)
        """,
        (
            creator_id,
            (message or "")[:2000],
            parsed.get("intent") or "no_action",
            _int(parsed.get("brand_id")),
            float(parsed.get("confidence") or 0),
            (action or "")[:240],
        ),
    )
    conn.commit()


def add_event(
    conn,
    creator_id: int,
    event_type: str,
    event_label: str,
    brand_id: Optional[int] = None,
    task_id: Optional[int] = None,
    event_data: Optional[Dict] = None,
    polly_notes: Optional[str] = None,
) -> int:
    cur = _cursor(conn)
    cur.execute(
        """
        INSERT INTO polly_timeline_events
            (creator_id, brand_id, task_id, event_type, event_label, event_icon, event_data, polly_notes)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING id
        """,
        (
            creator_id,
            brand_id,
            task_id,
            event_type,
            event_label,
            EVENT_ICONS.get(event_type, "💬"),
            Json(event_data or {}),
            polly_notes,
        ),
    )
    row = cur.fetchone()
    conn.commit()
    if event_type == "pitch_sent":
        try:
            from services.start_choice import mark_pitched_manually
            mark_pitched_manually(conn, creator_id)  # sent it themselves: the manual path, paid plan from here
        except Exception as err:  # noqa: BLE001
            print(f"[tracker] start choice manual mark skipped: {err}")
            try:
                conn.rollback()
            except Exception:
                pass
    if brand_id and event_type in THANOS_SIGNAL_EVENTS:
        from services.thanos import signals_changed
        signals_changed()  # the next ranking reads this pitch / reply / kit open
    return int(row["id"]) if row else 0


THANOS_SIGNAL_EVENTS = frozenset({
    "pitch_sent", "brand_replied_interested", "brand_replied_question", "brand_replied_rejected",
    "portfolio_viewed", "email_bounced",
})


def create_task(
    conn,
    creator_id: int,
    task_type: str,
    brand_id: Optional[int] = None,
    parent_id: Optional[int] = None,
    status: str = "pending",
    priority: int = 3,
    due_at: Optional[datetime] = None,
    metadata: Optional[Dict] = None,
    outcome: Optional[str] = None,
) -> int:
    cur = _cursor(conn)
    cur.execute(
        """
        INSERT INTO polly_tasks
            (creator_id, brand_id, parent_task_id, type, status, priority, due_at, metadata, outcome,
             completed_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING id
        """,
        (
            creator_id,
            brand_id,
            parent_id,
            task_type,
            status,
            priority,
            due_at,
            Json(metadata or {}),
            outcome,
            utc_now() if status == "completed" else None,
        ),
    )
    row = cur.fetchone()
    conn.commit()
    return int(row["id"]) if row else 0


def _open_tasks(conn, creator_id: int, types: Optional[List[str]] = None, brand_id: Optional[int] = None) -> List[Dict]:
    cur = _cursor(conn)
    sql = """
        SELECT t.*, b.brand_name AS brand_name, b.logo_url, b.category, b.slug
        FROM polly_tasks t
        LEFT JOIN pr_brands b ON b.id = t.brand_id
        WHERE t.creator_id = %s AND t.status = ANY(%s)
    """
    params: List[Any] = [creator_id, list(OPEN_STATUSES)]
    if types:
        sql += " AND t.type = ANY(%s)"
        params.append(types)
    if brand_id:
        sql += " AND t.brand_id = %s"
        params.append(brand_id)
    sql += " ORDER BY t.due_at NULLS LAST, t.priority ASC, t.id DESC"
    cur.execute(sql, params)
    return [dict(r) for r in cur.fetchall()]


def close_tasks(
    conn,
    creator_id: int,
    types: List[str],
    brand_id: Optional[int],
    status: str = "completed",
    outcome: Optional[str] = None,
) -> int:
    cur = _cursor(conn)
    sql = """
        UPDATE polly_tasks
        SET status = %s, outcome = COALESCE(%s, outcome), completed_at = NOW()
        WHERE creator_id = %s AND type = ANY(%s) AND status = ANY(%s)
    """
    params: List[Any] = [status, outcome, creator_id, types, list(OPEN_STATUSES)]
    if brand_id:
        sql += " AND brand_id = %s"
        params.append(brand_id)
    cur.execute(sql, params)
    conn.commit()
    return cur.rowcount or 0


def has_open_followups(conn, creator_id: int, brand_id: Optional[int]) -> bool:
    return bool(_open_tasks(conn, creator_id, ["follow_up_due", "pitch_sent"], brand_id))


def mark_pipeline_pitched(conn, creator_id: int, brand_id: int) -> None:
    """A sent pitch shows as pitched on the Tracker (it reads creator_pipeline): set pitched_at and
    send_confirmed, and move a 'saved' row to 'pitched'. Never moves a brand back from a later stage."""
    try:
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO creator_pipeline (creator_id, brand_id, stage, pitched_at, send_confirmed, created_at, updated_at)
            VALUES (%(c)s, %(b)s, 'pitched', NOW(), TRUE, NOW(), NOW())
            ON CONFLICT (creator_id, brand_id) DO UPDATE SET
                pitched_at = COALESCE(creator_pipeline.pitched_at, NOW()),
                send_confirmed = TRUE,
                stage = CASE WHEN COALESCE(creator_pipeline.stage, 'saved') = 'saved' THEN 'pitched'
                             ELSE creator_pipeline.stage END,
                updated_at = NOW()
        """, {"c": creator_id, "b": int(brand_id)})
    except Exception as err:
        print(f"[Polly tracker] pipeline mark skipped creator={creator_id} brand={brand_id}: {err}")
        try:
            conn.rollback()
        except Exception:
            pass


def record_pitch_sent(
    conn,
    creator_id: int,
    brand: Optional[Dict],
    drafted: bool = False,
    logged_from: Optional[str] = None,
) -> Dict[str, Any]:
    brand = brand or {}
    found = lookup_brand(conn, brand.get("id") or brand.get("brand_id"), brand.get("name") or brand.get("brand_name"))
    if found:
        brand_id = found["id"]
        name = found["name"]
    else:
        brand_id = _int(brand.get("id") or brand.get("brand_id"))
        name = str(brand.get("name") or brand.get("brand_name") or "this brand").strip()
    print(f"[Polly tracker] pitch_sent creator={creator_id} brand_id={brand_id} name={name!r} drafted={drafted}")
    if brand_id and not drafted:
        mark_pipeline_pitched(conn, creator_id, brand_id)
    existing = _open_tasks(conn, creator_id, ["follow_up_due"], brand_id) if brand_id else []
    parent = create_task(
        conn, creator_id, "pitch_sent", brand_id=brand_id,
        status="completed", priority=2, outcome="success" if not drafted else None,
        metadata={"brand_name": name, "drafted": drafted},
    )
    add_event(
        conn, creator_id,
        "pitch_sent" if not drafted else "pitch_drafted",
        f"Pitch sent · {name}" if not drafted else f"Pitch drafted · {name}",
        brand_id=brand_id, task_id=parent,
        event_data={"brand_name": name, **({"logged_from": logged_from} if logged_from else {})},
    )
    if existing:
        return {"task_id": parent, "brand_id": brand_id, "created_followups": False}
    now = utc_now()
    d4 = create_task(
        conn, creator_id, "follow_up_due", brand_id=brand_id, parent_id=parent,
        priority=2, due_at=now + timedelta(days=4),
        metadata={"brand_name": name, "wave": 4},
    )
    create_task(
        conn, creator_id, "follow_up_due", brand_id=brand_id, parent_id=parent,
        priority=2, due_at=now + timedelta(days=10),
        metadata={"brand_name": name, "wave": 10},
    )
    add_event(
        conn, creator_id, "follow_up_due",
        f"Follow-up scheduled · {name}",
        brand_id=brand_id, task_id=d4,
        polly_notes="Day 4 then day 10, then we drop.",
    )
    return {"task_id": parent, "brand_id": brand_id, "created_followups": True}


FOLLOWUP_GAP = timedelta(days=4)


def followup_unlocks_at(
    conn,
    creator_id: int,
    brand_id: Optional[int] = None,
    brand_name: Optional[str] = None,
    now: Optional[datetime] = None,
) -> Optional[datetime]:
    """When a follow-up to this brand is allowed, if that's still in the future.

    Counts from the last email that went out (first pitch or previous follow-up).
    None means go ahead: never pitched, gap passed, or the brand already replied.
    """
    bid = _int(brand_id)
    name = (brand_name or "").strip()
    if not bid and not name:
        return None
    cur = _cursor(conn)
    cur.execute(
        """
        SELECT
          MAX(e.occurred_at) FILTER (WHERE e.event_type = 'pitch_sent') AS last_sent,
          BOOL_OR(e.event_type IN ('brand_replied_interested', 'brand_replied_question',
                                   'brand_replied_rejected')) AS replied
        FROM polly_timeline_events e
        LEFT JOIN pr_brands b ON b.id = e.brand_id
        WHERE e.creator_id = %s
          AND (e.brand_id = %s OR (%s <> '' AND LOWER(b.brand_name) = LOWER(%s)))
        """,
        (creator_id, bid, name, name),
    )
    row = cur.fetchone() or {}
    last = row.get("last_sent")
    if not last or row.get("replied"):
        return None
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    ready = last + FOLLOWUP_GAP
    return ready if ready > (now or utc_now()) else None


def early_followup_brands(conn, creator_id: int) -> Dict[str, datetime]:
    """Brands emailed under 4 days ago with no reply, keyed by id and lowercased name."""
    cur = _cursor(conn)
    cur.execute(
        """
        SELECT e.brand_id, LOWER(COALESCE(b.brand_name, e.event_data->>'brand_name')) AS name,
               MAX(e.occurred_at) AS last_sent
        FROM polly_timeline_events e
        LEFT JOIN pr_brands b ON b.id = e.brand_id
        WHERE e.creator_id = %s AND e.event_type = 'pitch_sent' AND e.occurred_at > %s
          AND NOT EXISTS (
              SELECT 1 FROM polly_timeline_events r
              WHERE r.creator_id = e.creator_id AND r.brand_id = e.brand_id
                AND r.event_type IN ('brand_replied_interested', 'brand_replied_question',
                                     'brand_replied_rejected')
          )
        GROUP BY e.brand_id, 2
        """,
        (creator_id, utc_now() - FOLLOWUP_GAP),
    )
    out: Dict[str, datetime] = {}
    for row in cur.fetchall():
        last = row["last_sent"]
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        ready = last + FOLLOWUP_GAP
        if row.get("brand_id"):
            out[str(row["brand_id"])] = ready
        if row.get("name"):
            out[row["name"]] = ready
    return out


def drop_early_followups(chips: Optional[List[Dict]], early: Optional[Dict[str, datetime]]) -> List[Dict]:
    """Remove follow-up chips for brands still inside the 4-day window."""
    if not early:
        return list(chips or [])
    out = []
    for chip in chips or []:
        is_followup = isinstance(chip, dict) and (chip.get("is_followup") or chip.get("id") == "draft_followup")
        if is_followup:
            keys = (str(chip.get("brand_id") or ""), (chip.get("brand_name") or "").strip().lower())
            if any(k and k in early for k in keys):
                continue
            label = (chip.get("label") or "").lower()
            if any(not k.isdigit() and f" {k} " in f" {label} " for k in early):
                continue
        out.append(chip)
    return out


def record_campaign_applied(
    conn,
    creator_id: int,
    brand: Optional[Dict] = None,
) -> Dict[str, Any]:
    """Log a gifted-PR apply onto the creator Timeline. Idempotent per brand."""
    brand = brand or {}
    found = lookup_brand(conn, brand.get("id") or brand.get("brand_id"), brand.get("name") or brand.get("brand_name"))
    if found:
        brand_id = found["id"]
        name = found["name"]
    else:
        brand_id = _int(brand.get("id") or brand.get("brand_id"))
        name = str(brand.get("name") or brand.get("brand_name") or "this brand").strip()
    if not brand_id:
        return {"ok": False}
    cur = _cursor(conn)
    cur.execute(
        """
        SELECT id FROM polly_timeline_events
        WHERE creator_id = %s AND brand_id = %s AND event_type = 'campaign_applied'
        LIMIT 1
        """,
        (creator_id, brand_id),
    )
    if cur.fetchone():
        return {"ok": True, "brand_id": brand_id, "duplicate": True}
    existing_tasks = _open_tasks(conn, creator_id, ["campaign_applied"], brand_id)
    task_id = existing_tasks[0]["id"] if existing_tasks else create_task(
        conn, creator_id, "campaign_applied", brand_id=brand_id,
        status="pending", priority=3,
        metadata={
            "brand_name": name,
            "application_id": brand.get("application_id"),
            "source": "apply",
        },
    )
    add_event(
        conn, creator_id, "campaign_applied",
        f"Applied for gifted PR · {name}",
        brand_id=brand_id, task_id=task_id,
        event_data={"brand_name": name, "source": "apply"},
        polly_notes=f"You're in {name}'s applicant pool. They choose who gets PR.",
    )
    return {"ok": True, "brand_id": brand_id, "task_id": task_id}


def portfolio_view_alert(brand_name: str, brand_id: Optional[int] = None,
                         followup_at: Optional[datetime] = None) -> Dict[str, Any]:
    name = (brand_name or "this brand").strip() or "this brand"
    if followup_at:
        return {
            "message": (
                f"**{name}** just opened your kit from the pitch. That's a real look. "
                f"Give them until **{followup_at.strftime('%A')}** to answer. A bump sooner reads as pushy. "
                "I'll have the follow-up ready then."
            ),
            "chips": [
                {
                    "id": "checkin_replied",
                    "label": f"Got a reply from {name}?",
                    "action": "task_act",
                    "brand_id": brand_id,
                    "brand_name": name,
                }
            ],
        }
    return {
        "message": (
            f"**{name}** just opened your kit from the pitch. That's a real look — "
            "follow up while you're top of mind. Want me to draft a short bump?"
        ),
        "chips": [
            {
                "id": "draft_followup",
                "label": f"Draft {name} follow-up",
                "action": "generate_pitch",
                "brand_id": brand_id,
                "brand_name": name,
                "is_followup": True,
            }
        ],
    }


def _inject_portfolio_view_alert(
    conn, creator_id: int, brand_id: int, name: str
) -> bool:
    from services.polly_memory import load_thread, save_thread

    thread = load_thread(conn, creator_id)
    messages = list(thread.get("messages") or [])
    last = messages[-1] if messages else None
    last_text = ((last or {}).get("content") or "").lower()
    if (
        last
        and last.get("role") == "assistant"
        and last.get("kind") in ("alert", "nudge")
        and name.lower() in last_text
        and "opened your kit" in last_text
    ):
        return False
    alert = portfolio_view_alert(name, brand_id, followup_unlocks_at(conn, creator_id, brand_id, name))
    messages.append({
        "role": "assistant",
        "content": alert["message"],
        "task_chips": alert["chips"],
        "kind": "alert",
    })
    notes = dict(thread.get("notes") or {})
    notes["last_kit_view"] = {"brand_id": brand_id, "brand_name": name}
    save_thread(
        conn,
        creator_id,
        messages,
        thread.get("suggested_brands") or [],
        notes=notes,
    )
    return True


def record_portfolio_viewed(
    conn,
    creator_id: int,
    brand_id: Any,
    brand_name: Optional[str] = None,
    source: str = "kit_ref",
) -> Dict[str, Any]:
    """Log a brand kit view on the Polly timeline and ping the chat thread."""
    bid = _int(brand_id)
    if not creator_id or not bid:
        return {"recorded": False, "alerted": False}
    found = lookup_brand(conn, bid, brand_name)
    name = str((found or {}).get("name") or brand_name or "this brand").strip() or "this brand"
    cur = _cursor(conn)
    cur.execute(
        """
        SELECT id FROM polly_timeline_events
        WHERE creator_id = %s AND brand_id = %s AND event_type = 'portfolio_viewed'
          AND occurred_at > NOW() - INTERVAL '1 day'
        LIMIT 1
        """,
        (creator_id, bid),
    )
    if cur.fetchone():
        return {"recorded": False, "alerted": False}

    follows = _open_tasks(conn, creator_id, ["follow_up_due"], bid)
    if follows:
        ids = [t["id"] for t in follows if t.get("id")]
        if ids:
            cur.execute(
                "UPDATE polly_tasks SET priority = 1 WHERE id = ANY(%s)",
                (ids,),
            )
            conn.commit()
    else:
        cur.execute(
            "SELECT id FROM polly_tasks WHERE creator_id = %s AND brand_id = %s LIMIT 1",
            (creator_id, bid),
        )
        if not cur.fetchone():
            create_task(
                conn,
                creator_id,
                "pitch_sent",
                brand_id=bid,
                status="completed",
                priority=2,
                outcome="success",
                metadata={"brand_name": name, "source": source},
            )

    add_event(
        conn,
        creator_id,
        "portfolio_viewed",
        f"Viewed your portfolio · {name}",
        brand_id=bid,
        event_data={"brand_name": name, "source": source},
        polly_notes=(
            "Opened the kit from the pitch link. Real interest — "
            "follow up while you're top of mind."
        ),
    )
    alerted = False
    try:
        alerted = bool(_inject_portfolio_view_alert(conn, creator_id, bid, name))
    except Exception as err:
        print(f"[Polly tracker] kit-view alert skipped: {err}")
    print(f"[Polly tracker] portfolio_viewed creator={creator_id} brand_id={bid} name={name!r}")
    return {"recorded": True, "alerted": alerted, "brand_id": bid, "brand_name": name}


NEEDS_CONTACT_INTENTS = (
    "brand_replied_interested",
    "brand_replied_rejected",
    "brand_replied_question",
    "pr_shipped",
    "still_quiet",
)


def contact_logged(conn, creator_id: int, brand_id: Optional[int], name: Optional[str] = None) -> bool:
    """True when the brand's latest contact event is a send or a gifted-list application."""
    if not brand_id and not (name or "").strip():
        return False
    cur = _cursor(conn)
    cur.execute(
        """
        SELECT event_type FROM polly_timeline_events
        WHERE creator_id = %s
          AND event_type IN ('pitch_sent', 'pitch_not_sent', 'campaign_applied')
          AND (brand_id = %s OR (%s::int IS NULL AND LOWER(event_data->>'brand_name') = LOWER(%s)))
        ORDER BY occurred_at DESC, id DESC
        LIMIT 1
        """,
        (creator_id, brand_id, brand_id, (name or "").strip()),
    )
    row = cur.fetchone()
    return bool(row) and row["event_type"] != "pitch_not_sent"


def _other_contact_routes(conn, brand_id: Optional[int]) -> str:
    """'through their PR form (url) or a DM to @handle on Instagram', from the directory; '' when none."""
    if not brand_id:
        return ""
    try:
        cur = conn.cursor()
        cur.execute("""SELECT to_jsonb(b) ->> 'application_form_url', to_jsonb(b) ->> 'instagram_handle',
                              to_jsonb(b) ->> 'tiktok_handle'
                       FROM pr_brands b WHERE b.id = %s""", (brand_id,))
        row = cur.fetchone()
    except Exception as err:
        print(f"[Polly tracker] contact routes skipped: {err}")
        try:
            conn.rollback()
        except Exception:
            pass
        return ""
    if not row:
        return ""
    vals = list(row.values()) if isinstance(row, dict) else list(row)
    form, ig, tt = [(v or "").strip() for v in (vals + [None, None, None])[:3]]
    parts = []
    if form.startswith("http"):
        parts.append(f"through their PR form ({form})")
    handle = (ig or "").lstrip("@")
    if handle:
        parts.append(f"with a DM to @{handle} on Instagram")
    elif (tt or "").lstrip("@"):
        parts.append(f"with a DM to @{tt.lstrip('@')} on TikTok")
    return " or ".join(parts)


def _repair_bounced_contact(conn, creator_id: int, brand_id: Optional[int]) -> Dict[str, Any]:
    """Mark the bounced inbox bad for every creator and look for a verified one. Autopilot pitches are requeued."""
    if not brand_id:
        return {}
    try:
        from services.contact_repair import repair_after_bounce
        from services.polly_autopilot import last_sent_to, requeue_after_bounce

        bounced = last_sent_to(conn, creator_id, brand_id)
        fix = repair_after_bounce(conn, brand_id, bounced, creator_id=creator_id)
        if fix.get("new_email") and bounced:
            fix["requeued"] = requeue_after_bounce(conn, creator_id, brand_id, fix["new_email"])
        return fix
    except Exception as err:
        print(f"[Polly tracker] bounce repair skipped: {err}")
        try:
            conn.rollback()
        except Exception:
            pass
        return {}


REPLY_INTENTS = ("brand_replied_interested", "brand_replied_question", "brand_replied_rejected")
REPLY_DEDUPE_WINDOW = timedelta(minutes=30)
_REPLY_KIND_WORDS = {
    "brand_replied_interested": "interested",
    "brand_replied_question": "asked a question",
    "brand_replied_rejected": "passed",
}


def reply_event_data(parsed: Dict[str, Any]) -> Dict[str, Any]:
    """How we know about a reply and, when the creator said it in words, what they said. Polly quotes this back
    instead of making up what the brand wrote (Nov 2026: 'P. Louise replied on Nov 20 saying yes' when the
    creator had said they passed her email to marketing)."""
    data: Dict[str, Any] = {"source": str(parsed.get("source") or "creator")}
    said = " ".join(str(parsed.get("said") or "").split())
    if said:
        data["said"] = said[:300]
    return data


def _same_reply_logged_recently(conn, creator_id: int, brand_id: Optional[int], intent: str) -> bool:
    """The same reply logged twice within minutes is one reply (4280: 'asked a question' twice in one second;
    4753: three times in an evening)."""
    if not brand_id:
        return False
    try:
        cur = _cursor(conn)
        cur.execute(
            """SELECT 1 FROM polly_timeline_events
               WHERE creator_id = %s AND brand_id = %s AND event_type = %s AND occurred_at > %s LIMIT 1""",
            (creator_id, brand_id, intent, utc_now() - REPLY_DEDUPE_WINDOW),
        )
        return cur.fetchone() is not None
    except Exception as err:  # noqa: BLE001
        print(f"[tracker] reply dedupe check skipped: {err}")
        try:
            conn.rollback()
        except Exception:
            pass
        return False


def apply_lifecycle_intent(
    conn,
    creator_id: int,
    parsed: Dict[str, Any],
    brand: Optional[Dict] = None,
) -> Dict[str, Any]:
    """Create/update tasks from a classified lifecycle intent. Returns action summary."""
    intent = parsed.get("intent") or "no_action"
    brand = brand or {}
    brand_id = _int(parsed.get("brand_id") or brand.get("id") or brand.get("brand_id"))
    name = str(
        parsed.get("brand") or brand.get("name") or brand.get("brand_name") or ""
    ).strip() or "this brand"
    brand_row = {"id": brand_id, "name": name}
    action = "none"
    say_hint = ""
    chips: List[Dict] = []

    if intent in NEEDS_CONTACT_INTENTS and not contact_logged(conn, creator_id, brand_id, name):
        if intent in REPLY_INTENTS and parsed.get("source") == "creator" and (brand_id or name != "this brand"):
            # Dec 2026: creators told Polly "I heard back from XPN" / "Bubble accepted me" and were asked to confirm
            # a send first, at the exact moment a reply keeps them. A reply the creator reports proves the pitch
            # reached the brand, whether it went out from Newcollab, their own email, a DM or a form: log that
            # send, then the reply below. (Shipped / still quiet keep the check: those need a real send.)
            record_pitch_sent(conn, creator_id, {"id": brand_id, "name": name}, logged_from="reported_with_reply")
        else:
            return {
                "intent": intent,
                "action": "needs_sent_first",
                "say_hint": f"Did your **{name}** pitch go out from your email first? "
                            "Once I log the send, I'll log their reply.",
                "chips": [{"id": "sent_first", "label": f"Yes, I sent {name}", "action": "chat",
                           "brand_id": brand_id, "brand_name": name}],
                "brand_id": brand_id,
                "brand_name": name,
                "unmark_pitched": False,
            }

    if intent in REPLY_INTENTS and _same_reply_logged_recently(conn, creator_id, brand_id, intent):
        return {
            "intent": intent,
            "action": "already_logged",
            "say_hint": f"That's already on your Timeline: **{name}** {_REPLY_KIND_WORDS[intent]}.",
            "chips": [],
            "brand_id": brand_id,
            "brand_name": name,
            "unmark_pitched": False,
        }
    reply_data = reply_event_data(parsed) if intent in REPLY_INTENTS else None

    if intent == "pitch_sent":
        record_pitch_sent(conn, creator_id, brand_row, drafted=False)
        action = "pitch_sent+followups"
        say_hint = (
            f"Logged. **{name}** is on the board — I'll nudge you day 4 if they're quiet, "
            "day 10 for a last bump, then we move on."
        )
    elif intent == "brand_replied_interested":
        close_tasks(conn, creator_id, ["follow_up_due", "pitch_sent"], brand_id, outcome="success")
        tid = create_task(
            conn, creator_id, "pr_shipped", brand_id=brand_id, status="pending",
            priority=1, due_at=utc_now() + timedelta(days=8),
            metadata={"brand_name": name},
        )
        if not _open_tasks(conn, creator_id, ["reply_needed"], brand_id):
            create_task(
                conn, creator_id, "reply_needed", brand_id=brand_id, priority=1,
                due_at=utc_now() + REPLY_CHECK_AFTER,
                metadata={"brand_name": name, "after": "interested"},
            )
        add_event(
            conn, creator_id, "brand_replied_interested",
            f"Reply: interested · {name}",
            brand_id=brand_id, task_id=tid, event_data=reply_data,
        )
        action = "interested+awaiting_pr"
        say_hint = (
            f"Logged: **{name}** is interested. I'll track the PR. "
            "Reply with your address and put a usage rate on the table now: that's how a gifted "
            "yes turns into paid."
        )
        # Dec 2026: an unknown brand made this "Write my reply to this brand" and the reply was written to "this
        # brand". The chip now carries the brand, and stays generic when we don't know it.
        known = name != "this brand"
        chips = [{"id": "paid_reply", "label": f"Write my reply to {name}" if known else "Write my reply",
                  "action": "paid_reply", **({"brand_id": brand_id, "brand_name": name} if known else {})}]
    elif intent == "brand_replied_rejected":
        close_tasks(conn, creator_id, ["follow_up_due", "pitch_sent", "reply_needed"], brand_id,
                    status="dropped", outcome="rejected")
        add_event(
            conn, creator_id, "brand_replied_rejected",
            f"Reply: passed · {name}",
            brand_id=brand_id, event_data=reply_data,
        )
        action = "rejected"
        say_hint = (
            f"**{name}** passed. Not a reflection on you — it happens. "
            "Two things: I'll line up in-niche brands that actually recruit micros, "
            "and we should glance at your kit/bio before the next round."
        )
        chips = [
            {"id": "line_up", "label": "Line up brands", "action": "suggest_brands"},
            {"id": "walk_kit", "label": "Check my kit", "action": "coach_portfolio"},
        ]
    elif intent == "brand_replied_question":
        close_tasks(conn, creator_id, ["follow_up_due"], brand_id, outcome="partial")
        tid = create_task(
            conn, creator_id, "reply_needed", brand_id=brand_id, priority=1,
            due_at=utc_now() + timedelta(hours=24),
            metadata={"brand_name": name},
        )
        add_event(
            conn, creator_id, "brand_replied_question",
            f"Reply: they asked a question · {name}",
            brand_id=brand_id, task_id=tid, event_data=reply_data,
        )
        action = "reply_needed"
        say_hint = f"**{name}** asked something — reply inside 24h. Want help drafting it?"
        chips = NUDGE_CHIPS["reply_needed"]
    elif intent == "pr_shipped":
        close_tasks(conn, creator_id, ["pr_shipped"], brand_id, status="in_progress")
        open_ship = _open_tasks(conn, creator_id, ["pr_shipped"], brand_id)
        if not open_ship:
            create_task(
                conn, creator_id, "pr_shipped", brand_id=brand_id, status="in_progress",
                priority=2, metadata={"brand_name": name},
            )
        tid = create_task(
            conn, creator_id, "pr_received", brand_id=brand_id, priority=2,
            due_at=utc_now() + timedelta(days=8),
            metadata={"brand_name": name},
        )
        add_event(conn, creator_id, "pr_shipped", f"PR shipped · {name}", brand_id=brand_id, task_id=tid)
        action = "pr_shipped"
        say_hint = f"Tracking **{name}**. Ping me when the box lands."
    elif intent == "pr_received":
        close_tasks(conn, creator_id, ["pr_shipped", "pr_received"], brand_id, outcome="success")
        tid = create_task(
            conn, creator_id, "content_due", brand_id=brand_id, priority=2,
            due_at=utc_now() + timedelta(days=14),
            metadata={"brand_name": name},
        )
        add_event(conn, creator_id, "pr_received", f"PR arrived · {name}", brand_id=brand_id, task_id=tid)
        action = "content_due"
        say_hint = (
            f"Box is in. Film **{name}** within 14 days — 15–30s, product in the first 3 seconds. "
            "Tell me when it's live."
        )
    elif intent == "content_posted":
        close_tasks(conn, creator_id, ["content_due"], brand_id, outcome="success")
        tid = create_task(
            conn, creator_id, "paid_pitch_sent", brand_id=brand_id, status="pending",
            priority=3, due_at=utc_now() + timedelta(days=30),
            metadata={"brand_name": name},
        )
        add_event(conn, creator_id, "content_posted", f"Content posted · {name}", brand_id=brand_id, task_id=tid)
        action = "content_posted"
        say_hint = (
            f"Logged the post. Now ask **{name}** if they want to run it as an ad: "
            "that's paid usage on a video you already made."
        )
        chips = [{"id": "ad_usage", "label": f"Ask {name} to run it as an ad", "action": "ad_usage"}]
    elif intent == "payment_received":
        add_event(conn, creator_id, "milestone", f"Paid · {name}", brand_id=brand_id)
        action = "payment"
        say_hint = f"That's a paid collab on the board. **{name}** is now a relationship, not a one-off."
    elif intent == "portfolio_published":
        close_tasks(conn, creator_id, ["portfolio_incomplete"], None, outcome="success")
        add_event(conn, creator_id, "milestone", "My Kit published")
        action = "kit_live"
        say_hint = (
            "Kit's live. If you have a bio link slot, paste that URL — brands click it and we can "
            "see who viewed the kit. If not, keep pitching; it's already in the email."
        )
    elif intent == "offer_paid_deal":
        action = "paid_pitch"
        say_hint = f"We'll pitch **{name}** paid — I'll draft it with your proof, not vibes."
    elif intent == "email_bounced":
        close_tasks(
            conn, creator_id, ["follow_up_due", "pitch_sent", "reply_needed"], brand_id,
            status="dropped", outcome="no_response",
        )
        add_event(
            conn, creator_id, "email_bounced",
            f"Email bounced · {name}",
            brand_id=brand_id,
            polly_notes="Wrong inbox or dead address. Do not keep pitching this contact.",
        )
        action = "bounced"
        other = _other_contact_routes(conn, brand_id)
        if other:
            say_hint = (
                f"That's a bounce on **{name}**, not a no. I've stopped that inbox for everyone. "
                f"No verified replacement email yet, but you can still reach them {other}."
            )
        else:
            say_hint = (
                f"That's a bounce on **{name}**, not a no. I've stopped that inbox for everyone and "
                "couldn't find a verified replacement yet. Let's put that pitch on another brand."
            )
        chips = [
            {"id": "line_up", "label": "Next brand", "action": "suggest_brands"},
        ]
        fix = _repair_bounced_contact(conn, creator_id, brand_id)
        if fix.get("new_email"):
            new = fix["new_email"]
            if fix.get("requeued"):
                action = "bounced_resending"
                say_hint = (
                    f"**{name}**'s old inbox bounced. I found a verified one, {new}, and Autopilot "
                    "resends your pitch there on its next run. Nothing for you to do."
                )
            else:
                action = "bounced_new_inbox"
                say_hint = (
                    f"**{name}**'s old inbox bounced. I found a verified one: {new}. "
                    "Want me to put your pitch on it so you can resend?"
                )
                chips = [
                    {"id": "resend_new_inbox", "label": f"Resend to {new}", "action": "generate_pitch",
                     "brand_id": brand_id, "brand_name": name},
                    {"id": "line_up", "label": "Next brand", "action": "suggest_brands"},
                ]
    elif intent == "pitch_not_sent":
        close_tasks(
            conn, creator_id, ["follow_up_due", "pitch_sent"], brand_id,
            status="dropped", outcome="dropped_by_creator",
        )
        add_event(
            conn, creator_id, "pitch_not_sent",
            f"Pitch not sent · {name}",
            brand_id=brand_id,
            polly_notes="Draft only. Not on Timeline as sent.",
        )
        action = "not_sent"
        say_hint = (
            f"**{name}** is still a draft — I won't log it as sent. "
            "Tap **Send email** on its card when you're ready."
        )
        chips = [
            {
                "id": "draft_again",
                "label": f"Show {name} pitch",
                "action": "generate_pitch",
                "brand_id": brand_id,
                "brand_name": name,
            }
        ]
    elif intent == "still_quiet":
        action = "still_quiet"
        say_hint = (
            f"Quiet on **{name}** is normal at this stage. "
            "A short bump now is the move — not a new spray of brands."
        )
        chips = [
            {
                "id": "draft_followup",
                "label": f"Draft {name} follow-up",
                "action": "generate_pitch",
                "is_followup": True,
            }
        ]
    else:
        action = "none"

    for chip in chips:
        if brand_id:
            chip["brand_id"] = brand_id
        chip["brand_name"] = name

    return {
        "intent": intent,
        "action": action,
        "say_hint": say_hint,
        "chips": chips,
        "brand_id": brand_id,
        "brand_name": name,
        "unmark_pitched": intent == "pitch_not_sent",
    }


def load_creator_context(conn, creator_id: int) -> Dict[str, Any]:
    cur = _cursor(conn)
    active = _open_tasks(conn, creator_id)
    now = utc_now()
    due_soon = []
    for task in active:
        due = task.get("due_at")
        if due and due.tzinfo is None:
            due = due.replace(tzinfo=timezone.utc)
        if due and due <= now + timedelta(hours=24):
            due_soon.append(task)
    cur.execute(
        """
        SELECT e.*, b.brand_name
        FROM polly_timeline_events e
        LEFT JOIN pr_brands b ON b.id = e.brand_id
        WHERE e.creator_id = %s
        ORDER BY e.occurred_at DESC
        LIMIT 20
        """,
        (creator_id,),
    )
    recent = [dict(r) for r in cur.fetchall()]
    cur.execute(
        """
        SELECT e.brand_id, MAX(b.brand_name) AS brand_name, MAX(e.occurred_at) AS posted_at,
               BOOL_OR(e2.id IS NOT NULL) AS paid_asked
        FROM polly_timeline_events e
        LEFT JOIN pr_brands b ON b.id = e.brand_id
        LEFT JOIN polly_timeline_events e2
               ON e2.creator_id = e.creator_id AND e2.brand_id = e.brand_id
              AND e2.event_type IN ('paid_pitch_sent', 'payment_received')
        WHERE e.creator_id = %s AND e.event_type = 'content_posted' AND e.brand_id IS NOT NULL
        GROUP BY e.brand_id
        ORDER BY MAX(e.occurred_at) DESC
        LIMIT 20
        """,
        (creator_id,),
    )
    posted = [
        {"brand_id": r["brand_id"], "brand_name": r["brand_name"], "paid_asked": bool(r["paid_asked"]),
         "posted_at": r["posted_at"].isoformat() if r.get("posted_at") else None}
        for r in cur.fetchall()
    ]
    from services.polly_pain import checkin_due as _checkin_due
    pulse = _checkin_due({"active_tasks": active, "due_soon": due_soon})
    return {
        "posted_brands": posted,
        "active_tasks": _public_tasks(active),
        "due_soon": _public_tasks(due_soon),
        "checkin_due": pulse,
        "recent_timeline": [
            {
                "id": e.get("id"),
                "event_type": e.get("event_type"),
                "event_label": e.get("event_label"),
                "event_icon": e.get("event_icon"),
                "brand_id": e.get("brand_id"),
                "brand_name": e.get("brand_name"),
                "occurred_at": e.get("occurred_at").isoformat() if e.get("occurred_at") else None,
                "polly_notes": e.get("polly_notes"),
                **_reply_facts(e),
            }
            for e in recent
        ],
    }


def _reply_facts(event: Dict[str, Any]) -> Dict[str, Any]:
    if event.get("event_type") not in REPLY_INTENTS:
        return {}
    data = event.get("event_data") if isinstance(event.get("event_data"), dict) else {}
    out: Dict[str, Any] = {"how_we_know": "the creator told Polly" if data.get("source", "creator") == "creator"
                           else str(data.get("source"))}
    if data.get("said"):
        out["creator_said"] = data["said"]
    return out


def replies_on_record_text(recent: List[Dict[str, Any]]) -> str:
    """One line per logged reply: brand, kind, date, how we know, the creator's own words. The only reply facts
    Polly may state."""
    lines = []
    for e in recent or []:
        if e.get("event_type") not in REPLY_INTENTS:
            continue
        when = str(e.get("occurred_at") or "")[:10]
        line = (f"{e.get('brand_name') or 'a brand'}: {_REPLY_KIND_WORDS.get(e.get('event_type'), 'replied')}"
                f" (logged {when}, {e.get('how_we_know') or 'the creator told Polly'})")
        if e.get("creator_said"):
            line += f', their words: "{e["creator_said"]}"'
        lines.append(line)
    if not lines:
        return ""
    return ("REPLIES ON RECORD (the only reply facts you have; Newcollab never reads their inbox, so you have not "
            "seen any brand email): " + "; ".join(lines[:6]))


def _public_tasks(rows: List[Dict]) -> List[Dict[str, Any]]:
    out = []
    for t in rows:
        due = t.get("due_at")
        out.append({
            "id": t.get("id"),
            "type": t.get("type"),
            "status": t.get("status"),
            "priority": t.get("priority"),
            "brand_id": t.get("brand_id"),
            "brand_name": t.get("brand_name") or (t.get("metadata") or {}).get("brand_name"),
            "logo": t.get("logo_url"),
            "category": t.get("category"),
            "due_at": due.isoformat() if due else None,
            "created_at": t.get("created_at").isoformat() if t.get("created_at") else None,
            "nudge_count": t.get("polly_nudge_count") or 0,
            "metadata": t.get("metadata") or {},
        })
    return out


def _rel_status(tasks: List[Dict], events: List[Dict]) -> str:
    types = {t.get("type") for t in tasks if t.get("status") in OPEN_STATUSES}
    outcomes = {t.get("outcome") for t in tasks}
    event_types = {e.get("event_type") for e in events}
    if "retainer_active" in types or "paid_pitch_sent" in types and any(
        e.get("event_type") == "content_posted" for e in events
    ):
        if "retainer_active" in types:
            return "won"
    if {"dropped", "rejected"} & outcomes or "brand_replied_rejected" in event_types:
        if not types:
            return "dropped"
    if types & {"content_due", "pr_shipped", "pr_received", "reply_needed", "follow_up_due", "campaign_applied"}:
        return "active"
    if "content_posted" in event_types or "pr_shipped" in event_types:
        return "won"
    if "brand_replied_interested" in event_types:
        return "active"
    if "campaign_applied" in event_types:
        return "active"
    if not types:
        return "dropped" if "brand_replied_rejected" in event_types else "pitched"
    return "active"


def list_relationships(conn, creator_id: int, status: Optional[str] = None) -> List[Dict[str, Any]]:
    cur = _cursor(conn)
    cur.execute(
        """
        SELECT t.*, b.brand_name, b.logo_url, b.category, b.slug
        FROM polly_tasks t
        LEFT JOIN pr_brands b ON b.id = t.brand_id
        WHERE t.creator_id = %s AND t.brand_id IS NOT NULL
        ORDER BY t.created_at DESC
        """,
        (creator_id,),
    )
    tasks = [dict(r) for r in cur.fetchall()]
    cur.execute(
        """
        SELECT DISTINCT ON (brand_id) *
        FROM polly_timeline_events
        WHERE creator_id = %s AND brand_id IS NOT NULL
        ORDER BY brand_id, occurred_at DESC
        """,
        (creator_id,),
    )
    latest_events = {r["brand_id"]: dict(r) for r in cur.fetchall()}
    by_brand: Dict[int, List[Dict]] = {}
    for t in tasks:
        by_brand.setdefault(t["brand_id"], []).append(t)
    rows = []
    for brand_id, brand_tasks in by_brand.items():
        latest = latest_events.get(brand_id) or {}
        cur.execute(
            "SELECT event_type FROM polly_timeline_events WHERE creator_id = %s AND brand_id = %s",
            (creator_id, brand_id),
        )
        ev_types = [dict(r) for r in cur.fetchall()]
        rel = _rel_status(brand_tasks, ev_types + ([latest] if latest else []))
        open_t = [t for t in brand_tasks if t.get("status") in OPEN_STATUSES]
        headline = open_t[0] if open_t else brand_tasks[0]
        name = headline.get("brand_name") or (headline.get("metadata") or {}).get("brand_name")
        rows.append({
            "brand_id": brand_id,
            "name": name,
            "logo": headline.get("logo_url"),
            "category": headline.get("category"),
            "slug": headline.get("slug"),
            "status": rel,
            "stage_label": _stage_label(headline, latest),
            "last_event": latest.get("event_label"),
            "last_event_at": latest.get("occurred_at").isoformat() if latest.get("occurred_at") else None,
            "last_icon": latest.get("event_icon") or EVENT_ICONS.get(latest.get("event_type") or "", "💬"),
            "due_at": headline.get("due_at").isoformat() if headline.get("due_at") else None,
            "source": "apply" if any(t.get("type") == "campaign_applied" for t in brand_tasks) else "pitch",
        })
    rows = merge_application_relationships(rows, _creator_applications(conn, creator_id))
    try:
        attach_pitch_status(conn, creator_id, rows, tasks)
    except Exception as err:
        print(f"[Polly tracker] pitch status skipped: {err}")
        conn.rollback()
    order = {"active": 0, "won": 1, "pitched": 2, "dropped": 3}
    rows.sort(key=lambda r: r.get("last_event_at") or "", reverse=True)
    rows.sort(key=lambda r: order.get(r["status"], 9))
    if status == "applied":
        rows = [r for r in rows if r.get("source") in ("apply", "both")]
    elif status == "your_move":
        rows = [r for r in rows if (r.get("tracker") or {}).get("who_next") == "You"]
    elif status and status != "all":
        rows = [r for r in rows if r["status"] == status]
    return rows


def _events_by_brand(conn, creator_id: int, brand_ids: List[int]) -> Dict[int, List[Dict[str, Any]]]:
    if not brand_ids:
        return {}
    cur = _cursor(conn)
    cur.execute(
        """
        SELECT brand_id, event_type, occurred_at FROM polly_timeline_events
        WHERE creator_id = %s AND brand_id = ANY(%s)
        ORDER BY occurred_at ASC, id ASC
        """,
        (creator_id, brand_ids),
    )
    out: Dict[int, List[Dict[str, Any]]] = {}
    for row in cur.fetchall():
        out.setdefault(int(row["brand_id"]), []).append(dict(row))
    return out


def _row_stage(row: Dict[str, Any], events: List[Dict[str, Any]], open_tasks: List[Dict]) -> Optional[str]:
    from services.pitch_status import apply_stage, pitch_stage
    pitched = pitch_stage(events, open_tasks)
    if row.get("source") in ("apply", "both") and row.get("apply_status"):
        applied = apply_stage(row.get("apply_status"))
        if not pitched or applied in ("picked", "completed"):
            return applied
    return pitched


def attach_pitch_status(conn, creator_id: int, rows: List[Dict[str, Any]], tasks: List[Dict]) -> None:
    """Add one status, who acts next, its copy and the brand's signals to each relationship row."""
    from services.pitch_status import load_brand_signals, relationship_status
    ids = [int(r["brand_id"]) for r in rows if r.get("brand_id")]
    events = _events_by_brand(conn, creator_id, ids)
    signals = load_brand_signals(conn, creator_id, ids)
    for row in rows:
        bid = row.get("brand_id")
        if not bid:
            continue
        open_t = [t for t in tasks if t.get("brand_id") == bid and t.get("status") in OPEN_STATUSES]
        stage = _row_stage(row, events.get(int(bid)) or [], open_t)
        if not stage:
            continue
        due = next((t.get("due_at") for t in open_t if t.get("type") == "content_due"), None)
        tracker = relationship_status(stage, row.get("name") or "", signals.get(int(bid)), due)
        row["tracker"] = tracker
        row["stage_label"] = tracker["label"]
        if stage in ("dropped", "replied_rejected", "not_picked"):
            row["status"] = "dropped"


def _stage_label(task: Dict, latest: Dict) -> str:
    t = (task or {}).get("type")
    st = (task or {}).get("status")
    if (latest or {}).get("event_type") == "portfolio_viewed":
        return "Viewed your portfolio"
    if t == "content_due" and st in OPEN_STATUSES:
        return "Content due"
    if t == "follow_up_due" and st in OPEN_STATUSES:
        wave = (task.get("metadata") or {}).get("wave") or 4
        return f"Awaiting reply · day {wave} follow-up"
    if t == "reply_needed":
        return "Needs your reply"
    if t == "pr_shipped" or t == "pr_received":
        return "PR in transit" if t == "pr_shipped" else "PR arrived"
    if t == "campaign_applied" and st in OPEN_STATUSES:
        return "Applied"
    if (latest or {}).get("event_type") == "campaign_applied":
        return "Applied"
    if t == "paid_pitch_sent" and st in OPEN_STATUSES:
        return "Paid pitch window"
    if t == "retainer_active":
        return "Retainer active"
    if latest.get("event_type") == "brand_replied_rejected":
        return "Dropped"
    if latest.get("event_type") == "pitch_sent":
        return "Pitched"
    return (latest.get("event_label") or t or "On the board").split("·")[0].strip()


def _iso(value: Any) -> Optional[str]:
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


APPLY_STAGE = {
    "review": ("active", "Applied"),
    "ships": ("won", "Picked 🎉"),
    "posted": ("won", "Done"),
    "declined": ("dropped", "Not this time"),
    "skipped": ("dropped", "Not this time"),
}


def _creator_applications(conn, creator_id: int, brand_id: Optional[int] = None) -> List[Dict[str, Any]]:
    cur = _cursor(conn)
    sql = """
        SELECT a.id, a.brand_id, a.status, a.applied_at, a.updated_at,
               b.brand_name, b.logo_url, b.category, b.slug
        FROM brand_pr_applications a
        JOIN pr_brands b ON b.id = a.brand_id
        WHERE a.creator_id = %s
          AND COALESCE(a.status, 'review') <> 'hidden'
    """
    params: List[Any] = [creator_id]
    if brand_id:
        sql += " AND a.brand_id = %s"
        params.append(brand_id)
    sql += " ORDER BY a.applied_at DESC"
    try:
        cur.execute(sql, params)
        return [dict(r) for r in cur.fetchall()]
    except Exception as err:
        print(f"[Polly tracker] applications merge skipped: {err}")
        return []


def application_relationship(app: Dict[str, Any]) -> Dict[str, Any]:
    status_code = (app.get("status") or "review").strip().lower()
    rel_status, stage = APPLY_STAGE.get(status_code, APPLY_STAGE["review"])
    name = app.get("brand_name") or "Brand"
    return {
        "brand_id": app.get("brand_id"),
        "name": name,
        "logo": app.get("logo_url"),
        "category": app.get("category"),
        "slug": app.get("slug"),
        "status": rel_status,
        "stage_label": stage,
        "last_event": f"Applied for gifted PR · {name}",
        "last_event_at": _iso(app.get("updated_at") or app.get("applied_at")),
        "last_icon": EVENT_ICONS.get("campaign_applied", "🎁"),
        "due_at": None,
        "source": "apply",
        "apply_status": status_code,
    }


def merge_application_relationships(
    rows: List[Dict[str, Any]],
    apps: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    by_id: Dict[Any, Dict[str, Any]] = {}
    for row in rows:
        item = dict(row)
        item.setdefault("source", "pitch")
        by_id[item.get("brand_id")] = item
    rank = {"dropped": 0, "pitched": 1, "active": 2, "won": 3}
    for app in apps:
        rel = application_relationship(app)
        bid = rel.get("brand_id")
        if bid is None:
            continue
        existing = by_id.get(bid)
        if not existing:
            by_id[bid] = rel
            continue
        existing["source"] = "both" if existing.get("source") != "apply" else "apply"
        existing["apply_status"] = rel.get("apply_status")
        if rank.get(rel["status"], 0) >= rank.get(existing.get("status") or "", 0):
            existing["status"] = rel["status"]
            existing["stage_label"] = rel["stage_label"]
        if (rel.get("last_event_at") or "") >= (existing.get("last_event_at") or ""):
            existing["last_event"] = rel["last_event"]
            existing["last_event_at"] = rel["last_event_at"]
            existing["last_icon"] = rel["last_icon"]
    return list(by_id.values())


def application_timeline_events(
    app: Dict[str, Any],
    existing_types: Optional[set] = None,
) -> List[Dict[str, Any]]:
    existing_types = existing_types or set()
    name = app.get("brand_name") or "this brand"
    status = (app.get("status") or "review").strip().lower()
    app_id = app.get("id") or app.get("brand_id") or 0
    out: List[Dict[str, Any]] = []
    if "campaign_applied" not in existing_types:
        out.append({
            "id": f"app-{app_id}-applied",
            "event_type": "campaign_applied",
            "event_label": f"Applied for gifted PR · {name}",
            "event_icon": EVENT_ICONS.get("campaign_applied", "🎁"),
            "polly_notes": f"You're in {name}'s applicant pool. They choose who gets PR.",
            "occurred_at": _iso(app.get("applied_at")),
            "event_data": {"source": "apply", "apply_status": status},
            "source": "apply",
        })
    if status in ("ships", "posted") and "pr_shipped" not in existing_types:
        out.append({
            "id": f"app-{app_id}-ships",
            "event_type": "pr_shipped",
            "event_label": f"Picked · shipping · {name}",
            "event_icon": EVENT_ICONS.get("pr_shipped", "📦"),
            "polly_notes": "They picked you. Box is on the way.",
            "occurred_at": _iso(app.get("updated_at") or app.get("applied_at")),
            "event_data": {"source": "apply"},
            "source": "apply",
        })
    if status == "posted" and "content_posted" not in existing_types:
        out.append({
            "id": f"app-{app_id}-posted",
            "event_type": "content_posted",
            "event_label": f"Content posted · {name}",
            "event_icon": EVENT_ICONS.get("content_posted", "🎥"),
            "occurred_at": _iso(app.get("updated_at")),
            "event_data": {"source": "apply"},
            "source": "apply",
        })
    if status in ("declined", "skipped") and "brand_replied_rejected" not in existing_types:
        out.append({
            "id": f"app-{app_id}-passed",
            "event_type": "brand_replied_rejected",
            "event_label": f"Not this time · {name}",
            "event_icon": EVENT_ICONS.get("brand_replied_rejected", "🔴"),
            "polly_notes": "Not this round. Next in-niche brand is the move.",
            "occurred_at": _iso(app.get("updated_at") or app.get("applied_at")),
            "event_data": {"source": "apply"},
            "source": "apply",
        })
    return out


def brand_timeline(conn, creator_id: int, brand_id: int) -> Dict[str, Any]:
    cur = _cursor(conn)
    cur.execute(
        """
        SELECT id, brand_name AS name, logo_url AS logo, category, slug, description
        FROM pr_brands WHERE id = %s
        """,
        (brand_id,),
    )
    brand = cur.fetchone()
    if not brand:
        return {}
    cur.execute(
        """
        SELECT * FROM polly_timeline_events
        WHERE creator_id = %s AND brand_id = %s
        ORDER BY occurred_at ASC, id ASC
        """,
        (creator_id, brand_id),
    )
    events = []
    for row in cur.fetchall():
        events.append({
            "id": row["id"],
            "event_type": row["event_type"],
            "event_label": row["event_label"],
            "event_icon": row["event_icon"] or EVENT_ICONS.get(row["event_type"], "💬"),
            "polly_notes": row["polly_notes"],
            "occurred_at": row["occurred_at"].isoformat() if row["occurred_at"] else None,
            "event_data": row["event_data"] or {},
            "source": (row.get("event_data") or {}).get("source") or "pitch",
        })
    apps = _creator_applications(conn, creator_id, brand_id=brand_id)
    if apps:
        existing_types = {e.get("event_type") for e in events}
        for extra in application_timeline_events(apps[0], existing_types):
            events.append(extra)
        events.sort(key=lambda e: (e.get("occurred_at") or "", str(e.get("id") or "")))
    open_t = _open_tasks(conn, creator_id, brand_id=brand_id)
    next_action = None
    if open_t:
        top = open_t[0]
        next_action = {
            "type": top.get("type"),
            "label": _stage_label(top, {}),
            "due_at": top.get("due_at").isoformat() if top.get("due_at") else None,
            "hint": NUDGE_COPY.get("follow_up_d4", "").format(
                brand=brand["name"]
            ) if top.get("type") == "follow_up_due" else None,
        }
    tracker = None
    try:
        from services.pitch_status import load_brand_signals, relationship_status
        row = {"source": "apply" if apps else "pitch",
               "apply_status": (apps[0].get("status") if apps else None)}
        logged = [e for e in events if isinstance(e.get("id"), int)]
        stage = _row_stage(row, logged, open_t)
        if stage:
            due = next((t.get("due_at") for t in open_t if t.get("type") == "content_due"), None)
            sig = load_brand_signals(conn, creator_id, [brand_id]).get(int(brand_id))
            tracker = relationship_status(stage, brand["name"], sig, due)
    except Exception as err:
        print(f"[Polly tracker] brand pitch status skipped: {err}")
        conn.rollback()
    return {
        "brand": dict(brand),
        "status": _rel_status(
            [{"type": t.get("type"), "status": t.get("status"), "outcome": t.get("outcome")} for t in open_t]
            + [{"type": e["event_type"], "status": "completed", "outcome": None} for e in events],
            events,
        ),
        "events": events,
        "open_tasks": _public_tasks(open_t),
        "next_action": next_action,
        "tracker": tracker,
    }


def apply_task_chip(
    conn,
    creator_id: int,
    chip_id: str,
    task_id: Optional[int] = None,
    brand_id: Optional[int] = None,
    brand_name: Optional[str] = None,
) -> Dict[str, Any]:
    cur = _cursor(conn)
    task = None
    if task_id:
        cur.execute(
            "SELECT t.*, b.brand_name FROM polly_tasks t LEFT JOIN pr_brands b ON b.id = t.brand_id WHERE t.id = %s AND t.creator_id = %s",
            (task_id, creator_id),
        )
        task = cur.fetchone()
    brand_id = brand_id or (task.get("brand_id") if task else None)
    name = (
        (task.get("brand_name") if task else None)
        or (brand_name or "").strip()
        or "this brand"
    )
    chip_id = (chip_id or "").strip().lower()

    if chip_id in ("snooze_24h", "filming_weekend", "ran_out"):
        hours = 72 if chip_id == "filming_weekend" else 24
        if task:
            cur.execute(
                "UPDATE polly_tasks SET snoozed_until = %s, status = 'snoozed' WHERE id = %s",
                (utc_now() + timedelta(hours=hours), task["id"]),
            )
            conn.commit()
        return {"ok": True, "route": "chat", "say": f"Got it — I'll ping you on **{name}** in a bit."}

    if chip_id == "reply_sent":
        close_tasks(conn, creator_id, ["reply_needed"], brand_id, outcome="success")
        add_event(conn, creator_id, "creator_replied", f"Replied · {name}", brand_id=brand_id)
        return {"ok": True, "route": "chat",
                "say": f"Nice. I'll check whether your **{name}** box ships in about a week."}

    if chip_id == "reply_help":
        return {"ok": True, "route": "chat", "brand_id": brand_id, "brand_name": name}

    if chip_id in ("move_on",):
        close_tasks(conn, creator_id, ["follow_up_due", "pitch_sent", "reply_needed"], brand_id,
                    status="dropped", outcome="no_response")
        add_event(conn, creator_id, "dropped", f"Moved on · {name}", brand_id=brand_id)
        return {"ok": True, "route": "suggest_brands", "say": f"Dropped **{name}**. Let's hit a live roster instead."}

    if chip_id == "pr_arrived":
        parsed = {"intent": "pr_received", "brand_id": brand_id, "brand": name, "confidence": 1}
        result = apply_lifecycle_intent(conn, creator_id, parsed, {"id": brand_id, "name": name})
        return {"ok": True, "route": "chat", "say": result.get("say_hint"), "chips": result.get("chips")}

    if chip_id in ("pr_not_yet", "pr_nothing"):
        if task:
            cur.execute(
                "UPDATE polly_tasks SET due_at = %s WHERE id = %s",
                (utc_now() + timedelta(days=3), task["id"]),
            )
            conn.commit()
        return {"ok": True, "route": "chat", "say": f"I'll check **{name}** again in a few days."}

    if chip_id in ("draft_followup", "draft_it", "draft_final"):
        return {
            "ok": True,
            "route": "generate_pitch",
            "brand_id": brand_id,
            "brand_name": name,
            "is_followup": True,
        }

    if chip_id in ("line_up", "line_up_more", "walk_kit", "more_brands", "not_a_fit"):
        return {
            "ok": True,
            "route": "coach_portfolio" if chip_id == "walk_kit" else "suggest_brands",
        }

    from services.polly_pain import reply_kind_chips

    if chip_id == "checkin_mistake":
        # Dec 2026: ~1 in 8 "I heard back" taps were accidental. Nothing is logged until they say what the brand said.
        return {"ok": True, "route": "chat", "say": f"No problem, nothing was logged for **{name}**.",
                "brand_id": brand_id, "brand_name": name}
    if chip_id == "checkin_replied":
        return {
            "ok": True,
            "route": "chat",
            "say": f"Nice. What did **{name}** say: a gifted offer, a paid offer, a question, or a pass?",
            "chips": reply_kind_chips({"id": brand_id, "name": name}, task_id=task_id),
            "brand_id": brand_id,
            "brand_name": name,
        }
    if chip_id in ("checkin_interested", "checkin_gifted"):
        result = apply_lifecycle_intent(
            conn, creator_id,
            {"intent": "brand_replied_interested", "brand_id": brand_id, "brand": name, "confidence": 1},
            {"id": brand_id, "name": name},
        )
        _tracker_deal(conn, creator_id, brand_id, name, "gifted_offer")
        return {"ok": True, "route": "chat", "say": result.get("say_hint"), "chips": result.get("chips"), "brand_id": brand_id, "brand_name": name}
    if chip_id == "checkin_paid":
        apply_lifecycle_intent(
            conn, creator_id,
            {"intent": "brand_replied_interested", "brand_id": brand_id, "brand": name, "confidence": 1},
            {"id": brand_id, "name": name},
        )
        _tracker_deal(conn, creator_id, brand_id, name, "paid_offer")
        return {
            "ok": True, "route": "chat",
            "say": (f"A paid offer from **{name}**, that's the goal. Add what they offered on your Tracker so it "
                    "counts toward your month, and I'll help you answer with your rate."),
            "chips": [
                {"id": "open_tracker_deal", "label": "Add the amount", "action": "link", "brand_id": brand_id,
                 "brand_name": name, "href": f"/creator/dashboard/tracker?brand={brand_id}&step=amount"},
                {"id": "draft_followup", "label": "Help me answer", "action": "task_act", "brand_id": brand_id,
                 "brand_name": name},
            ],
            "brand_id": brand_id, "brand_name": name,
        }
    if chip_id == "checkin_question":
        result = apply_lifecycle_intent(
            conn, creator_id,
            {"intent": "brand_replied_question", "brand_id": brand_id, "brand": name, "confidence": 1},
            {"id": brand_id, "name": name},
        )
        _tracker_deal(conn, creator_id, brand_id, name, "question")
        return {"ok": True, "route": "chat", "say": result.get("say_hint"), "chips": result.get("chips"), "brand_id": brand_id, "brand_name": name}
    if chip_id in ("checkin_passed",):
        result = apply_lifecycle_intent(
            conn, creator_id,
            {"intent": "brand_replied_rejected", "brand_id": brand_id, "brand": name, "confidence": 1},
            {"id": brand_id, "name": name},
        )
        _tracker_deal(conn, creator_id, brand_id, name, "closed", reason="They passed")
        return {"ok": True, "route": "chat", "say": result.get("say_hint"), "chips": result.get("chips"), "brand_id": brand_id, "brand_name": name}
    if chip_id == "checkin_bounced":
        result = apply_lifecycle_intent(
            conn, creator_id,
            {"intent": "email_bounced", "brand_id": brand_id, "brand": name, "confidence": 1},
            {"id": brand_id, "name": name},
        )
        return {"ok": True, "route": "chat", "say": result.get("say_hint"), "chips": result.get("chips"), "brand_id": brand_id, "brand_name": name}
    if chip_id == "checkin_not_sent":
        result = apply_lifecycle_intent(
            conn, creator_id,
            {"intent": "pitch_not_sent", "brand_id": brand_id, "brand": name, "confidence": 1},
            {"id": brand_id, "name": name},
        )
        return {
            "ok": True,
            "route": "chat",
            "say": result.get("say_hint"),
            "chips": result.get("chips"),
            "brand_id": brand_id,
            "brand_name": name,
            "unmark_pitched": True,
        }
    if chip_id == "checkin_quiet":
        due = task.get("due_at") if task else None
        if due and getattr(due, "tzinfo", None) is None:
            due = due.replace(tzinfo=timezone.utc)
        early = bool(due and due > utc_now())
        if early:
            return {
                "ok": True,
                "route": "chat",
                "say": (
                    f"Too soon to chase **{name}** — most PR inboxes need a few days. "
                    "I'll nudge you on day 4 if they're still quiet. "
                    "Want me to line up the next brand in the meantime?"
                ),
                "chips": [
                    {"id": "line_up", "label": "Line up brands", "action": "suggest_brands"},
                ],
                "brand_id": brand_id,
                "brand_name": name,
            }
        result = apply_lifecycle_intent(
            conn, creator_id,
            {"intent": "still_quiet", "brand_id": brand_id, "brand": name, "confidence": 1},
            {"id": brand_id, "name": name},
        )
        return {
            "ok": True,
            "route": "generate_pitch",
            "is_followup": True,
            "brand_id": brand_id,
            "brand_name": name,
            "say": result.get("say_hint"),
        }
    return {"ok": True, "route": "chat"}


def _nudge_key(task: Dict) -> str:
    t = task.get("type")
    wave = (task.get("metadata") or {}).get("wave")
    if t == "follow_up_due" and wave == 10:
        return "follow_up_d10"
    if t == "follow_up_due" and wave == 14:
        return "follow_up_d14"
    if t == "follow_up_due":
        created = task.get("created_at") or utc_now()
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        if utc_now() - created >= timedelta(days=13):
            return "follow_up_d14"
        return "follow_up_d4"
    if t == "reply_needed":
        return "reply_interested" if (task.get("metadata") or {}).get("after") == "interested" else "reply_needed"
    if t in ("pr_shipped", "pr_received"):
        return "pr_shipped"
    if t == "content_due":
        return "content_due"
    return ""


def due_nudges_for_creator(conn, creator_id: int, limit: int = 1) -> List[Dict[str, Any]]:
    now = utc_now()
    tasks = _open_tasks(conn, creator_id)
    out = []
    for task in tasks:
        snooze = task.get("snoozed_until")
        if snooze:
            if snooze.tzinfo is None:
                snooze = snooze.replace(tzinfo=timezone.utc)
            if snooze > now:
                continue
        due = task.get("due_at")
        if not due:
            continue
        if due.tzinfo is None:
            due = due.replace(tzinfo=timezone.utc)
        if due > now:
            continue
        last = task.get("polly_last_nudge_at")
        if last:
            if last.tzinfo is None:
                last = last.replace(tzinfo=timezone.utc)
            if now - last < timedelta(hours=20):
                continue
        if int(task.get("polly_nudge_count") or 0) >= 3:
            continue
        key = _nudge_key(task)
        if not key:
            continue
        name = task.get("brand_name") or (task.get("metadata") or {}).get("brand_name") or "this brand"
        copy = NUDGE_COPY[key].format(brand=name)
        chips = []
        for chip in NUDGE_CHIPS.get(key) or []:
            item = dict(chip)
            item["task_id"] = task.get("id")
            item["brand_id"] = task.get("brand_id")
            item["brand_name"] = name
            chips.append(item)
        out.append({
            "task_id": task.get("id"),
            "brand_id": task.get("brand_id"),
            "brand_name": name,
            "key": key,
            "message": copy,
            "chips": chips,
        })
        if len(out) >= limit:
            break
    return out


def mark_nudged(conn, task_id: int) -> None:
    cur = _cursor(conn)
    cur.execute(
        """
        UPDATE polly_tasks
        SET polly_last_nudge_at = NOW(), polly_nudge_count = COALESCE(polly_nudge_count, 0) + 1
        WHERE id = %s
        """,
        (task_id,),
    )
    conn.commit()


def nudge_idempotency_key(nudge: Dict, now: Optional[datetime] = None) -> str:
    brand = nudge.get("brand_id") or str(nudge.get("brand_name") or "").strip().lower()
    return f"nudge:{brand}:{nudge.get('key') or ''}:{(now or utc_now()).date().isoformat()}"


def deliver_nudge(conn, creator_id: int, nudge: Dict) -> bool:
    """Post the nudge in chat. False when it's a repeat (same copy just posted, or same key today)."""
    from services.polly_memory import (
        load_thread, note_sent_within, record_note_sent, repeats_recent_note, save_thread,
    )

    mark_nudged(conn, nudge["task_id"])
    thread = load_thread(conn, creator_id)
    messages = list(thread.get("messages") or [])
    key = nudge_idempotency_key(nudge)
    if repeats_recent_note(messages, nudge["message"]) or note_sent_within(conn, creator_id, key, timedelta(days=1)):
        print(f"[Polly tracker] nudge skipped as repeat creator={creator_id} key={key}")
        return False
    add_event(
        conn, creator_id, "polly_nudge_sent",
        f"Polly nudge · {nudge.get('brand_name')}",
        brand_id=nudge.get("brand_id"),
        task_id=nudge.get("task_id"),
        event_data={"key": nudge.get("key")},
    )
    messages.append({
        "role": "assistant",
        "content": nudge["message"],
        "task_chips": nudge.get("chips") or [],
        "kind": "nudge",
    })
    save_thread(conn, creator_id, messages, thread.get("suggested_brands") or [], notes=thread.get("notes"))
    record_note_sent(conn, creator_id, key)
    return True


def process_due_nudges(
    conn,
    creator_limit: int = 40,
    delivered: Optional[List[Dict[str, Any]]] = None,
) -> int:
    """Cron: one nudge per creator per run, max 1/day already gated.

    Appends ``{"creator_id", "nudge"}`` to ``delivered`` so the caller can email them.
    """
    cur = _cursor(conn)
    cur.execute(
        """
        SELECT creator_id, MIN(due_at) AS first_due FROM polly_tasks
        WHERE status = ANY(%s) AND due_at IS NOT NULL AND due_at <= NOW()
          AND COALESCE(polly_nudge_count, 0) < 3
          AND (polly_last_nudge_at IS NULL OR polly_last_nudge_at < NOW() - INTERVAL '20 hours')
          AND (snoozed_until IS NULL OR snoozed_until <= NOW())
        GROUP BY creator_id
        ORDER BY first_due ASC
        LIMIT %s
        """,
        (list(OPEN_STATUSES), creator_limit),
    )
    sent = 0
    for row in cur.fetchall():
        cid = row["creator_id"]
        nudges = due_nudges_for_creator(conn, cid, limit=1)
        if not nudges:
            continue
        try:
            if not deliver_nudge(conn, cid, nudges[0]):
                continue
            sent += 1
            if delivered is not None:
                delivered.append({"creator_id": cid, "nudge": nudges[0]})
        except Exception as err:
            print(f"[Polly tracker] nudge failed creator={cid}: {err}")
    return sent


def maybe_bootstrap_nudge(conn, creator_id: int) -> Optional[Dict[str, Any]]:
    nudges = due_nudges_for_creator(conn, creator_id, limit=1)
    if not nudges:
        return None
    # Don't rewrite the thread on every page load — only if last nudge was >20h
    return nudges[0]


def maybe_deliver_login_checkin(
    conn,
    creator_id: int,
    context: Optional[Dict] = None,
) -> Optional[Dict[str, Any]]:
    """On login, ask for a pitch update 24h in — before the day-4 follow-up deadline."""
    from services.polly_pain import checkin_ask, checkin_chips

    pulse = (context or {}).get("checkin_due") or {}
    name = (pulse.get("brand_name") or "").strip()
    task_id = pulse.get("task_id")
    if not name or not task_id:
        return None

    cur = _cursor(conn)
    cur.execute(
        """
        SELECT due_at, polly_last_nudge_at, polly_nudge_count, metadata
        FROM polly_tasks
        WHERE id = %s AND creator_id = %s
        """,
        (task_id, creator_id),
    )
    row = cur.fetchone()
    if not row:
        return None
    last = row.get("polly_last_nudge_at")
    now = utc_now()
    if last:
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        if now - last < timedelta(hours=20):
            return None
    if int(row.get("polly_nudge_count") or 0) >= 3:
        return None

    early = bool(pulse.get("early"))
    key = "checkin_24h" if early else "follow_up_d4"
    payload = {
        "task_id": task_id,
        "brand_id": pulse.get("brand_id"),
        "brand_name": name,
        "key": key,
        "message": (checkin_ask(name) if early else NUDGE_COPY[key].format(brand=name)),
        "chips": checkin_chips(
            {"id": pulse.get("brand_id"), "name": name},
            task_id=task_id,
            early=early,
        ),
    }
    return payload if deliver_nudge(conn, creator_id, payload) else None


def morning_brief(context: Optional[Dict], first_name: Optional[str] = None) -> Optional[Dict[str, Any]]:
    context = context or {}
    active = context.get("active_tasks") or []
    due = context.get("due_soon") or []
    views = _portfolio_views(context)
    from services.polly_pain import checkin_chips, checkin_due
    pulse = context.get("checkin_due") or checkin_due(context)
    if not active and not due and not views and not pulse:
        return None
    name = (first_name or "").strip() or "there"
    watched = []
    seen_watch = set()
    for e in views[:3]:
        line = f"{e.get('brand_name') or 'A brand'} — viewed your portfolio"
        key = line.lower()
        if key in seen_watch:
            continue
        seen_watch.add(key)
        watched.append(line)
    for t in (due + active)[:5]:
        label = t.get("brand_name") or "a brand"
        line = f"{label} — {t.get('type', '').replace('_', ' ')}"
        key = line.lower()
        if key in seen_watch:
            continue
        seen_watch.add(key)
        watched.append(line)
    if views:
        hot = views[0]
        p_name = hot.get("brand_name") or "a brand"
        p_type = "viewed your portfolio"
        summary = (
            f"**{p_name}** viewed your portfolio. That's the signal — "
            "follow up while you're top of mind."
        )
        if active:
            summary += f" You've also got {len(active)} open item{'s' if len(active) != 1 else ''} on the board."
        chips = [
            {
                "id": "draft_followup",
                "label": f"Draft {p_name} follow-up",
                "action": "generate_pitch",
                "brand_id": hot.get("brand_id"),
                "brand_name": p_name,
                "is_followup": True,
            }
        ]
    elif pulse and pulse.get("brand_name"):
        from services.polly_pain import checkin_ask
        p_name = pulse.get("brand_name")
        p_type = "check-in"
        early = bool(pulse.get("early"))
        summary = (
            checkin_ask(p_name)
            if early
            else (
                f"Quick pulse on **{p_name}**. "
                "Reply, bounce, passed, still quiet, or never sent — tap it and I'll move."
            )
        )
        chips = checkin_chips(
            {"id": pulse.get("brand_id"), "name": p_name},
            task_id=pulse.get("task_id"),
            early=early,
        )
    else:
        if not (due or active):
            return None
        priority = (due or active)[0]
        p_name = priority.get("brand_name") or "your next brand"
        p_type = (priority.get("type") or "").replace("_", " ")
        summary = (
            f"You've got {len(active)} open item{'s' if len(active) != 1 else ''} on the board. "
            f"Priority is **{p_name}** ({p_type})."
        )
        chips = []
        if priority.get("type") == "follow_up_due":
            chips = [
                {
                    "id": "draft_followup",
                    "label": f"Draft {p_name} follow-up",
                    "action": "generate_pitch",
                    "brand_id": priority.get("brand_id"),
                    "brand_name": p_name,
                    "task_id": priority.get("id"),
                    "is_followup": True,
                }
            ]
        elif priority.get("type") == "content_due":
            chips = [{"id": "need_idea", "label": "Need a filming plan", "action": "chat"}]
        else:
            chips = [{"id": "line_up", "label": "Line up brands", "action": "suggest_brands"}]
    return {
        "kind": "brief",
        "title": f"Morning {name}",
        "summary": summary,
        "priority": f"{p_name} · {p_type}",
        "watched": watched[:5],
        "chips": chips,
    }


def _tracker_deal(conn, creator_id: int, brand_id, name: str, action: str, reason: Optional[str] = None) -> None:
    """Check-in answers move the brand on the creator's Tracker. The lifecycle intent already logged the reply event."""
    if not brand_id:
        return
    try:
        from services.creator_tracker import record_deal
        record_deal(conn, creator_id, int(brand_id), action, brand_name=name, reason=reason, log_event=False)
    except Exception as err:
        print(f"[tracker] check-in deal skipped creator={creator_id} brand={brand_id}: {err}")
        try:
            conn.rollback()
        except Exception:
            pass



_UNDO_EVENTS = ("brand_replied_interested", "brand_replied_question", "brand_replied_rejected", "paid_ask_drafted")


def reported_reply(conn, creator_id: int, brand_id: Any) -> Optional[Dict[str, Any]]:
    """The reply event the creator reported for this brand (kind and date), or None. Read-only."""
    if not brand_id:
        return None
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("""SELECT event_type, occurred_at FROM polly_timeline_events
                   WHERE creator_id = %s AND brand_id = %s AND event_type LIKE 'brand_replied%%'
                   ORDER BY occurred_at DESC LIMIT 1""", (creator_id, int(brand_id)))
    row = cur.fetchone()
    if not row:
        return None
    return {"kind": row["event_type"].replace("brand_replied_", ""), "logged_on": row["occurred_at"].date().isoformat()}


def undo_reported_reply(conn, creator_id: int, brand_id: Any) -> Dict[str, Any]:
    """Remove a reply the creator logged by mistake: its timeline events (and the paid ask drafted from it), and the
    Tracker card goes back to 'pitched'. Replies are only ever creator-reported (Polly can't read the inbox)."""
    if not brand_id:
        return {"removed": 0}
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("""DELETE FROM polly_timeline_events
                   WHERE creator_id = %s AND brand_id = %s AND event_type = ANY(%s)
                   RETURNING occurred_at""", (creator_id, int(brand_id), list(_UNDO_EVENTS)))
    rows = cur.fetchall()
    try:
        cur.execute("""UPDATE creator_deals SET stage = 'pitched', offered_at = NULL, updated_at = NOW()
                       WHERE creator_id = %s AND brand_id = %s AND stage IN ('replied', 'offered', 'negotiating')""",
                    (creator_id, int(brand_id)))
    except Exception:  # noqa: BLE001 -- no Tracker table yet
        conn.rollback()
        return {"removed": 0}
    conn.commit()
    first = min((r["occurred_at"] for r in rows), default=None)
    return {"removed": len(rows), "logged_on": first.date().isoformat() if first else None}
