"""The creator's goal and Tracker: one monthly collab goal (paid deals + gifted products), every brand in one
pipeline, and the dates that matter.

Why (Nov 2026): Pro members cancelled after "70 brands pitched, no replies" with no sense of progress. A creator's
real aim is a paid UGC deal; gifted PR is the way in. So one dollar goal counts both (gifted products at retail
value), the pitch math shows how many brands the goal needs, and every brand sits on one board with its next step.

What moves by itself: lined up / pitched / followed up (Autopilot queue + Polly pitches), kit views.
What the creator taps: "Brand replied" (gifted offer, paid offer + amount, question, passed), then booked / box
arrived / posted / paid. Gmail read access (pending Google review) will make replies automatic later.
"""

from __future__ import annotations

import math
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from psycopg2.extras import RealDictCursor

# Defaults until a creator has their own numbers (30+ pitches with check-ins).
DEFAULT_REPLY_RATE = 0.08
DEFAULT_DEAL_RATE = 0.30
OWN_RATES_MIN_PITCHES = 30
GIFTED_AVG_CENTS = 4000
# Typical paid UGC per-video rate by follower band (USD cents): (max_followers, low, high).
RATE_BANDS = (
    (2_000, 8000, 15000),
    (10_000, 12000, 25000),
    (50_000, 20000, 40000),
    (10**12, 35000, 70000),
)
GOAL_MIN_CENTS = 5000
GOAL_MAX_CENTS = 5_000_000

COLUMNS = (
    ("lined_up", "Lined up"),
    ("pitched", "Pitched"),
    ("followed_up", "Followed up"),
    ("replied", "Wrote back"),
    ("negotiating", "Talking money"),
    ("booked", "Confirmed"),
    ("done", "Paid / received"),
)
DEAL_TYPES = ("gifted", "paid", "gig")
DEAL_STAGES = ("replied", "offered", "negotiating", "booked", "shipped", "arrived", "posted", "paid", "closed")
STAGE_COLUMN = {
    "replied": "replied", "offered": "replied", "negotiating": "negotiating", "booked": "booked",
    "shipped": "booked", "arrived": "booked", "posted": "done", "paid": "done", "closed": "closed",
}
REPLY_EVENTS = ("brand_replied_interested", "brand_replied_question", "brand_replied_rejected")
FREE_MONTHLY_PITCHES = 3

_READY = False


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt):
    if dt is None:
        return None
    if isinstance(dt, date) and not isinstance(dt, datetime):
        return datetime(dt.year, dt.month, dt.day, tzinfo=timezone.utc)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def month_key(now: Optional[datetime] = None) -> str:
    return (now or _now()).strftime("%Y-%m")


def month_bounds(now: Optional[datetime] = None) -> Tuple[datetime, datetime]:
    now = now or _now()
    start = datetime(now.year, now.month, 1, tzinfo=timezone.utc)
    end = datetime(now.year + (now.month // 12), (now.month % 12) + 1, 1, tzinfo=timezone.utc)
    return start, end


def _cur(conn):
    return conn.cursor(cursor_factory=RealDictCursor)


def ensure_tables(conn) -> None:
    global _READY
    if _READY:
        return
    from services.db_ddl import ensure_index
    cur = conn.cursor()
    cur.execute("""CREATE TABLE IF NOT EXISTS creator_goals (
        creator_id INTEGER NOT NULL, month CHAR(7) NOT NULL, amount_cents INTEGER NOT NULL,
        source TEXT NOT NULL DEFAULT 'suggested', created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), PRIMARY KEY (creator_id, month))""")
    cur.execute("""CREATE TABLE IF NOT EXISTS creator_deals (
        id SERIAL PRIMARY KEY, creator_id INTEGER NOT NULL, brand_id INTEGER, brand_name TEXT NOT NULL,
        deal_type TEXT NOT NULL DEFAULT 'gifted', stage TEXT NOT NULL DEFAULT 'replied', value_cents INTEGER,
        deliverables TEXT, offered_at TIMESTAMPTZ, booked_at TIMESTAMPTZ, due_date DATE, shipped_at TIMESTAMPTZ,
        arrived_at TIMESTAMPTZ, posted_at TIMESTAMPTZ, payment_due DATE, paid_at TIMESTAMPTZ,
        closed_at TIMESTAMPTZ, closed_reason TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
    ensure_index(cur, "CREATE UNIQUE INDEX IF NOT EXISTS uq_creator_deals_brand ON creator_deals (creator_id, brand_id) "
                      "WHERE brand_id IS NOT NULL")
    ensure_index(cur, "CREATE INDEX IF NOT EXISTS idx_creator_deals_creator ON creator_deals (creator_id, updated_at DESC)")
    cur.execute("""CREATE TABLE IF NOT EXISTS creator_pitch_plan (
        creator_id INTEGER NOT NULL, brand_id INTEGER NOT NULL, brand_name TEXT, planned_for DATE NOT NULL,
        offer TEXT NOT NULL DEFAULT 'gifted', created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        PRIMARY KEY (creator_id, brand_id))""")
    cur.execute("ALTER TABLE creator_goals ADD COLUMN IF NOT EXISTS planned_at TIMESTAMPTZ")
    cur.execute("""CREATE TABLE IF NOT EXISTS creator_milestones (
        creator_id INTEGER NOT NULL, key TEXT NOT NULL, at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        PRIMARY KEY (creator_id, key))""")
    conn.commit()
    _READY = True


# ---------------------------------------------------------------------------
# Goal suggestion and pitch math
# ---------------------------------------------------------------------------

def creator_profile(conn, creator_id: int) -> Dict[str, Any]:
    cur = _cur(conn)
    cur.execute("""SELECT c.id, c.user_id, c.followers_count, c.social_follower_count, c.creator_niches, c.niche,
                          COALESCE(c.subscription_tier, 'free') AS tier, c.unlocks_tier,
                          c.pitches_sent_this_week, c.last_pitch_reset,
                          d.engagement_rate
                   FROM creators c LEFT JOIN creator_profile_data d ON d.user_id = c.user_id
                   WHERE c.id = %s""", (creator_id,))
    row = dict(cur.fetchone() or {})
    followers = 0
    for k in ("social_follower_count", "followers_count"):
        try:
            followers = max(followers, int(row.get(k) or 0))
        except (TypeError, ValueError):
            pass
    row["followers"] = followers
    row["is_pro"] = str(row.get("tier") or "").lower() == "pro" or row.get("unlocks_tier") == "pro"
    try:
        from services.creator_niches import recorded_niches
        row["niches"] = recorded_niches(row)
    except Exception:
        row["niches"] = []
    return row


def rate_band(followers: int) -> Tuple[int, int]:
    for cap, low, high in RATE_BANDS:
        if followers < cap:
            return low, high
    return RATE_BANDS[-1][1], RATE_BANDS[-1][2]


def _round_goal(cents: float) -> int:
    step = 5000 if cents < 200000 else 10000
    return int(max(GOAL_MIN_CENTS, round(cents / step) * step))


def suggest_goal(profile: Dict[str, Any]) -> Dict[str, Any]:
    """Starter / suggested / stretch monthly goals from followers (and engagement), with the reason shown."""
    followers = int(profile.get("followers") or 0)
    low, high = rate_band(followers)
    mid = (low + high) / 2
    try:
        er = float(profile.get("engagement_rate") or 0)
    except (TypeError, ValueError):
        er = 0.0
    er_pct = er * 100 if 0 < er < 1 else er
    if not 0 < er_pct <= 30:  # scraped values like 70% are data errors, not engagement
        er_pct = 0.0
    boost = 1.15 if er_pct >= 4 else 1.0
    options = [
        {"id": "starter", "amount_cents": _round_goal(mid * 1.5), "deals": 2},
        {"id": "suggested", "amount_cents": _round_goal(mid * 3 * boost), "deals": 4},
        {"id": "stretch", "amount_cents": _round_goal(mid * 6 * boost), "deals": 7},
    ]
    return {
        "options": options,
        "recommended": "suggested",
        "basis": {
            "followers": followers,
            "niches": profile.get("niches") or [],
            "engagement_pct": round(er_pct, 1) if er_pct else None,
            "rate_low_cents": low, "rate_high_cents": high, "gifted_avg_cents": GIFTED_AVG_CENTS,
        },
    }


def own_rates(conn, creator_id: int) -> Dict[str, Any]:
    """The creator's reply and deal rates once they have enough data, else the defaults."""
    cur = _cur(conn)
    cur.execute("""SELECT
          (SELECT COUNT(*) FROM polly_autopilot_queue WHERE creator_id = %(c)s AND sent_at IS NOT NULL)
          + (SELECT COUNT(*) FROM creator_pipeline WHERE creator_id = %(c)s
             AND (pitched_at IS NOT NULL OR send_confirmed IS TRUE)) AS pitched,
          (SELECT COUNT(DISTINCT brand_id) FROM polly_timeline_events WHERE creator_id = %(c)s
             AND event_type = ANY(%(ev)s)) AS replied,
          (SELECT COUNT(*) FROM creator_deals WHERE creator_id = %(c)s
             AND stage IN ('booked','shipped','arrived','posted','paid')) AS deals""",
                {"c": creator_id, "ev": list(REPLY_EVENTS)})
    row = dict(cur.fetchone() or {})
    pitched, replied, deals = (int(row.get(k) or 0) for k in ("pitched", "replied", "deals"))
    if pitched >= OWN_RATES_MIN_PITCHES and replied >= 1:
        reply = min(0.30, max(0.02, replied / pitched))
        deal = min(0.60, max(0.10, (deals / replied) if replied else DEFAULT_DEAL_RATE))
        return {"reply_rate": reply, "deal_rate": deal, "source": "yours"}
    return {"reply_rate": DEFAULT_REPLY_RATE, "deal_rate": DEFAULT_DEAL_RATE, "source": "default"}


def pitch_math(goal_cents: int, followers: int, rates: Dict[str, Any]) -> Dict[str, Any]:
    low, high = rate_band(followers)
    avg = int((low + high) / 2)
    deals = max(1, math.ceil(goal_cents / avg))
    pitches = math.ceil(deals / (rates["reply_rate"] * rates["deal_rate"]))
    return {"avg_deal_cents": avg, "deals": deals, "pitches": pitches,
            "reply_rate": round(rates["reply_rate"], 3), "deal_rate": round(rates["deal_rate"], 3),
            "rates_source": rates["source"]}


def get_goal(conn, creator_id: int, month: Optional[str] = None) -> Optional[Dict[str, Any]]:
    ensure_tables(conn)
    cur = _cur(conn)
    cur.execute("SELECT amount_cents, source, month FROM creator_goals WHERE creator_id = %s AND month = %s",
                (creator_id, month or month_key()))
    row = cur.fetchone()
    if row:
        return dict(row)
    # Carry last month's goal forward (the creator set it once; it stays until they change it).
    cur.execute("""SELECT amount_cents, source FROM creator_goals WHERE creator_id = %s AND month < %s
                   ORDER BY month DESC LIMIT 1""", (creator_id, month or month_key()))
    prev = cur.fetchone()
    if prev:
        set_goal(conn, creator_id, int(prev["amount_cents"]), prev["source"], month=month, sync_autopilot=False)
        return {"amount_cents": int(prev["amount_cents"]), "source": prev["source"], "month": month or month_key()}
    return None


def set_goal(conn, creator_id: int, amount_cents: int, source: str = "custom", month: Optional[str] = None,
             sync_autopilot: bool = True) -> Dict[str, Any]:
    ensure_tables(conn)
    amount = int(max(GOAL_MIN_CENTS, min(GOAL_MAX_CENTS, int(amount_cents))))
    source = source if source in ("suggested", "custom", "default") else "custom"
    cur = conn.cursor()
    cur.execute("""INSERT INTO creator_goals (creator_id, month, amount_cents, source) VALUES (%s, %s, %s, %s)
                   ON CONFLICT (creator_id, month) DO UPDATE SET amount_cents = EXCLUDED.amount_cents,
                   source = EXCLUDED.source, updated_at = NOW()""", (creator_id, month or month_key(), amount, source))
    conn.commit()
    if sync_autopilot:
        sync_autopilot_target(conn, creator_id, amount)
    return {"amount_cents": amount, "source": source, "month": month or month_key()}


def sync_autopilot_target(conn, creator_id: int, goal_cents: int) -> Optional[int]:
    """Autopilot's monthly pitch count follows the goal's pitch math, unless the creator set it by hand."""
    try:
        from services.polly_autopilot import STANDARD_TARGET_MAX, clamp_target, ensure_autopilot_tables
        ensure_autopilot_tables(conn)
        prof = creator_profile(conn, creator_id)
        # A goal never switches anyone onto the 20-a-day plan: that one is picked by hand.
        target = min(STANDARD_TARGET_MAX,
                     clamp_target(pitch_math(goal_cents, prof["followers"], own_rates(conn, creator_id))["pitches"]))
        cur = conn.cursor()
        cur.execute("""UPDATE polly_autopilot SET monthly_target = %s, target_source = 'goal', updated_at = NOW()
                       WHERE creator_id = %s AND COALESCE(target_source, '') <> 'manual'""", (target, creator_id))
        conn.commit()
        return target
    except Exception as err:
        print(f"[tracker] autopilot target sync skipped: {err}")
        conn.rollback()
        return None


# ---------------------------------------------------------------------------
# Deals
# ---------------------------------------------------------------------------

def _brand_name(conn, brand_id: Optional[int]) -> str:
    if not brand_id:
        return ""
    cur = conn.cursor()
    cur.execute("SELECT brand_name FROM pr_brands WHERE id = %s", (brand_id,))
    row = cur.fetchone()
    return (row[0] if row and not isinstance(row, dict) else (row or {}).get("brand_name")) or ""


def get_deal(conn, creator_id: int, brand_id: int) -> Optional[Dict[str, Any]]:
    ensure_tables(conn)
    cur = _cur(conn)
    cur.execute("SELECT * FROM creator_deals WHERE creator_id = %s AND brand_id = %s", (creator_id, brand_id))
    row = cur.fetchone()
    return dict(row) if row else None


ACTIONS = {
    # action: (deal_type or None to keep, stage, timestamp column, reply event)
    "gifted_offer": ("gifted", "offered", "offered_at", "brand_replied_interested"),
    "paid_offer": ("paid", "negotiating", "offered_at", "brand_replied_interested"),
    "question": (None, "replied", None, "brand_replied_question"),
    "booked": (None, "booked", "booked_at", None),
    "shipped": ("gifted", "shipped", "shipped_at", None),
    "arrived": ("gifted", "arrived", "arrived_at", None),
    "posted": (None, "posted", "posted_at", None),
    "paid": ("paid", "paid", "paid_at", None),
    "closed": (None, "closed", "closed_at", "brand_replied_rejected"),
}


# Stages after the deal was agreed: closing the card from here is the creator wrapping up, not the brand passing.
WON_STAGES = ("booked", "shipped", "arrived", "posted", "paid", "done")


def _dollars_to_cents(raw: Any) -> Optional[int]:
    if raw in (None, ""):
        return None
    try:
        return max(0, int(round(float(str(raw).replace("$", "").replace(",", "").strip()) * 100)))
    except (TypeError, ValueError):
        return None


def record_deal(conn, creator_id: int, brand_id: Optional[int], action: str, *, brand_name: str = "",
                amount: Any = None, due_date: Optional[str] = None, payment_due: Optional[str] = None,
                deliverables: Optional[str] = None, reason: Optional[str] = None,
                log_event: bool = True) -> Dict[str, Any]:
    """One tap on a deal: 'Brand replied' answers and every later step. Returns the deal row."""
    ensure_tables(conn)
    if action not in ACTIONS:
        raise ValueError(f"unknown action {action}")
    deal_type, stage, ts_col, reply_event = ACTIONS[action]
    name = (brand_name or _brand_name(conn, brand_id) or "Brand").strip()[:120]
    value = _dollars_to_cents(amount)
    existing = get_deal(conn, creator_id, brand_id) if brand_id else None
    if value is None and not existing and deal_type == "gifted":
        value = _gifted_value(conn, creator_id, brand_id)
    cur = _cur(conn)
    if existing:
        sets = ["stage = %s", "updated_at = NOW()"]
        params: List[Any] = [stage]
        if deal_type:
            sets.append("deal_type = %s")
            params.append(deal_type)
        if ts_col:
            sets.append(f"{ts_col} = COALESCE({ts_col}, NOW())")
        if value is not None:
            sets.append("value_cents = %s")
            params.append(value)
        for col, val in (("due_date", due_date), ("payment_due", payment_due), ("deliverables", deliverables),
                         ("closed_reason", reason)):
            if val:
                sets.append(f"{col} = %s")
                params.append(val)
        if stage != "closed":
            sets.append("closed_at = NULL")
        cur.execute(f"UPDATE creator_deals SET {', '.join(sets)} WHERE id = %s RETURNING *", (*params, existing["id"]))
    else:
        cur.execute(
            f"""INSERT INTO creator_deals (creator_id, brand_id, brand_name, deal_type, stage, value_cents, due_date,
                    payment_due, deliverables, closed_reason{', ' + ts_col if ts_col else ''})
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s{', NOW()' if ts_col else ''}) RETURNING *""",
            (creator_id, brand_id, name, deal_type or "gifted", stage, value, due_date or None, payment_due or None,
             deliverables, reason))
    deal = dict(cur.fetchone())
    conn.commit()
    if action == "closed" and existing and existing.get("stage") in WON_STAGES:
        # Closing a deal the brand already offered (gifted box sent, paid deal done) isn't the brand passing.
        # Dec 2026: XPN sent a creator products, she closed the card, and it logged "brand rejected" (which also
        # counts against the brand in Thanos).
        reply_event = None
    if brand_id and log_event:
        _log_event(conn, creator_id, brand_id, name, action, reply_event, deal)
    return deal


def _gifted_value(conn, creator_id: int, brand_id: Optional[int]) -> Optional[int]:
    if not brand_id:
        return None
    try:
        cur = conn.cursor()
        cur.execute("""SELECT COALESCE(cp.package_value, cp.pr_package_value)
                       FROM creator_pipeline cp WHERE cp.creator_id = %s AND cp.brand_id = %s
                       ORDER BY cp.id DESC LIMIT 1""", (creator_id, brand_id))
        row = cur.fetchone()
        if row and row[0]:
            return int(float(row[0]) * 100)
    except Exception:
        conn.rollback()
    return GIFTED_AVG_CENTS


def _log_event(conn, creator_id, brand_id, name, action, reply_event, deal) -> None:
    """Timeline events keep Autopilot and Polly in sync: a reply event stops that brand's follow-ups."""
    try:
        from services.polly_tracker import add_event
        labels = {
            "gifted_offer": f"Gifted offer · {name}", "paid_offer": f"Paid offer · {name}",
            "question": f"Brand replied · {name}", "booked": f"Booked · {name}", "shipped": f"Box shipped · {name}",
            "arrived": f"Box arrived · {name}", "posted": f"Content posted · {name}", "paid": f"Paid · {name}",
            "closed": f"Closed · {name}",
        }
        event_type = reply_event or {"posted": "content_posted", "arrived": "pr_received", "shipped": "pr_shipped",
                                     "paid": "milestone", "booked": "milestone",
                                     "closed": "dropped"}.get(action, "milestone")
        add_event(conn, creator_id, event_type, labels.get(action, name), brand_id=brand_id,
                  event_data={"deal_id": deal.get("id"), "action": action, "value_cents": deal.get("value_cents")})
    except Exception as err:
        print(f"[tracker] event skipped: {err}")
        try:
            conn.rollback()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Board, calendar, goal progress
# ---------------------------------------------------------------------------

def _fmt_day(dt) -> str:
    dt = _aware(dt)
    return f"{dt.strftime('%a')} {dt.day} {dt.strftime('%b')}" if dt else ""


FOLLOWUP_GAP = timedelta(days=4)  # same window as services.polly_tracker.FOLLOWUP_GAP


def _followup_opens(card: Dict[str, Any], now: datetime) -> Optional[datetime]:
    """When a follow-up to this brand opens, if that's still ahead (4 days after the last email out)."""
    last = card.get("_last_sent")
    if not last:
        return None
    ready = last + FOLLOWUP_GAP
    return ready if ready > now else None


def _queue_rows(conn, creator_id: int) -> List[Dict[str, Any]]:
    cur = _cur(conn)
    cur.execute("""SELECT q.id, q.brand_id, q.brand_name, q.status, q.scheduled_for, q.sent_at, q.followups_sent,
                          q.followup_status, q.followup_due_at, q.followup_sent_at, q.pitch_meta, q.created_at,
                          LEFT(q.body, 2000) AS body,
                          b.logo_url AS logo, b.category
                   FROM polly_autopilot_queue q LEFT JOIN pr_brands b ON b.id = q.brand_id
                   WHERE q.creator_id = %s AND q.status IN ('draft', 'approved', 'sent')
                   ORDER BY q.created_at DESC LIMIT 400""", (creator_id,))
    return [dict(r) for r in cur.fetchall()]


_PAID_ASK = re.compile(r"\b(my rate|rates? (?:start|are|is)|per video|paid (?:collab|partnership|ugc)|"
                       r"budget|\$\s?\d{2,})", re.I)


def pitch_offer(meta: Optional[Dict[str, Any]], body: Optional[str] = None) -> str:
    """'paid' | 'gifted' | 'gig' for one Autopilot pitch: the offer Autopilot recorded, else read from the pitch."""
    meta = meta if isinstance(meta, dict) else {}
    if meta.get("origin") == "paid_gig":
        return "gig"
    if meta.get("offer") in ("paid", "gifted"):
        return meta["offer"]
    return "paid" if _PAID_ASK.search(body or "") else "gifted"


# Goal-driven mix: the bigger the goal (vs what one paid video earns), the more pitches ask for a paid deal.
PAID_SHARE_MIN, PAID_SHARE_MAX = 0.3, 0.8


# Nov 2026 audit: 90% of pitches said "No fee", including creators with rates on their kit and 84k-546k
# followers. Creators who've priced their work, or have the audience brands pay for, ask for paid more often.
PAID_SHARE_WITH_RATES = 0.5
PAID_SHARE_BIG_AUDIENCE = 0.6
BIG_AUDIENCE = 20000


def paid_share(goal_cents: int, followers: int, deal_intent: Optional[str] = None, has_rates: bool = False) -> float:
    low, high = rate_band(followers)
    videos = goal_cents / ((low + high) / 2)          # paid videos the goal is worth
    share = PAID_SHARE_MIN + (PAID_SHARE_MAX - PAID_SHARE_MIN) * min(1.0, max(0.0, (videos - 1) / 6))
    if has_rates:
        share = max(share, PAID_SHARE_WITH_RATES)
    if followers >= BIG_AUDIENCE:
        share = max(share, PAID_SHARE_BIG_AUDIENCE)
    if deal_intent == "paid":
        share = max(share, 0.7)
    return round(share, 2)


def kit_has_rates(conn, creator_id: int) -> bool:
    try:
        cur = conn.cursor()
        cur.execute("SELECT rates_reel, rates_tiktok, rates_photo FROM creators WHERE id = %s", (creator_id,))
        row = cur.fetchone()
        return bool(row) and any(v not in (None, 0, "", "0") for v in row)
    except Exception:
        conn.rollback()
        return False


# ---------------------------------------------------------------------------
# Paid or gifted, per brand: the creator's settings and goal set how many paid asks; the brands most likely to
# pay for UGC get them, and brands known for gifting get the gifted ask (their likeliest yes).
# ---------------------------------------------------------------------------

# Brands with a paid signal go first; brands we know nothing about (0) can take a paid ask after them; brands
# that gift or work on affiliate (negative) always get the gifted ask, their likeliest yes.
PAID_MIN_SCORE = 0


def brand_paid_scores(conn, brand_ids: List[int], followers: int = 0) -> Dict[int, int]:
    """How likely each brand is to pay a creator for UGC, from what we know about how it collaborates:
    +3 says it pays creators / posts paid UGC gigs, +2 runs creator-style (UGC) ads, +1 runs ads or does both
    gifted and paid; -2 confirmed gifting, -1 lists gifting / affiliate as its collab type, -1 far out of the
    creator's reach (a gifted ask is their better odds there)."""
    ids = [int(b) for b in brand_ids or [] if b]
    if not ids:
        return {}
    cur = conn.cursor()
    try:
        cur.execute("SAVEPOINT paid_scores")
        cur.execute("""
            SELECT b.id,
                   COALESCE(b.payment_offered, FALSE)
                     OR EXISTS (SELECT 1 FROM opportunities o WHERE LOWER(o.brand_name) = LOWER(b.brand_name)
                                AND o.pr_brand_id IS NULL AND o.created_at >= NOW() - INTERVAL '120 days') AS pays,
                   COALESCE(s.ugc_style, FALSE) AS ugc_ads,
                   (COALESCE(s.active_ad_count, 0) > 0 OR b.source = 'meta_ads_library') AS ads,
                   LOWER(COALESCE(b.collaboration_type::text, '')) AS collab,
                   b.gifting_confirmed_at IS NOT NULL AS gifts,
                   COALESCE(b.min_followers, 0) AS min_followers
            FROM pr_brands b LEFT JOIN brand_ad_signals s ON s.brand_id = b.id
            WHERE b.id = ANY(%s)""", (ids,))
        rows = cur.fetchall()
        cur.execute("RELEASE SAVEPOINT paid_scores")
    except Exception as err:
        # Inside the caller's transaction (plan_week): undo only this read, never the plan written so far.
        print(f"[tracker] paid scores skipped: {err}")
        cur.execute("ROLLBACK TO SAVEPOINT paid_scores")
        return {}
    out = {}
    for bid, pays, ugc_ads, ads, collab, gifts, min_f in rows:
        score = 3 * bool(pays) + 2 * bool(ugc_ads) + (1 if (ads or collab == "both") else 0)
        score -= 2 * bool(gifts) + (1 if collab in ("gifting", "gifted", "affiliate") else 0)
        if followers and int(min_f or 0) > followers * 1.25:
            score -= 1
        out[int(bid)] = score
    return out


def offer_focus(conn, creator_id: int) -> str:
    """The creator's own setting wins: 'paid' or 'gifted' in Autopilot settings, or gifted-only in Polly prefs."""
    cur = conn.cursor()
    focus = "auto"
    try:
        cur.execute("SAVEPOINT offer_focus")
        cur.execute("SELECT deal_focus FROM polly_autopilot WHERE creator_id = %s", (creator_id,))
        row = cur.fetchone()
        focus = (row[0] if row else None) or "auto"
        if focus == "auto":
            cur.execute("SELECT notes FROM polly_threads WHERE creator_id = %s", (creator_id,))
            row = cur.fetchone()
            from services.polly_prefs import gifted_only
            if row and isinstance(row[0], dict) and gifted_only(row[0]):
                focus = "gifted"
        cur.execute("RELEASE SAVEPOINT offer_focus")
    except Exception:
        cur.execute("ROLLBACK TO SAVEPOINT offer_focus")
    return focus if focus in ("auto", "paid", "gifted") else "auto"


def allocate_offers(conn, creator_id: int, brand_ids: List[int], share: float, paid_n: int = 0, total_n: int = 0,
                    followers: int = 0) -> Dict[int, str]:
    """Paid / gifted for each new brand. The goal's paid share sets how many paid asks; they go to the brands most
    likely to pay (score >= PAID_MIN_SCORE), never to a brand that only gifts. Fewer paid-likely brands -> fewer paid
    asks, so no brand gets an ask it's unlikely to say yes to."""
    ids = [int(b) for b in brand_ids or [] if b]
    focus = offer_focus(conn, creator_id)
    if focus in ("paid", "gifted"):
        return {b: focus for b in ids}
    want = max(0, round(share * (total_n + len(ids))) - paid_n)
    scores = brand_paid_scores(conn, ids, followers)
    likely = sorted((b for b in ids if scores.get(b, 0) >= PAID_MIN_SCORE), key=lambda b: -scores.get(b, 0))
    paid = set(likely[:want])
    return {b: ("paid" if b in paid else "gifted") for b in ids}


def next_offer(conn, creator_id: int, deal_intent: Optional[str] = None, brand_id: Optional[int] = None) -> str:
    """For Autopilot's 'auto' focus: paid or gifted for the next pitch, keeping this month's mix on the goal's share."""
    goal = get_goal(conn, creator_id)
    prof = creator_profile(conn, creator_id)
    cents = int(goal["amount_cents"]) if goal else next(
        o["amount_cents"] for o in suggest_goal(prof)["options"] if o["id"] == "suggested")
    share = paid_share(cents, prof["followers"], deal_intent, has_rates=kit_has_rates(conn, creator_id))
    cur = conn.cursor()
    cur.execute("""SELECT pitch_meta, LEFT(body, 2000) FROM polly_autopilot_queue
                   WHERE creator_id = %s AND created_at >= date_trunc('month', NOW()) AND status <> 'skipped'""",
                (creator_id,))
    offers = [pitch_offer(r[0], r[1]) for r in cur.fetchall()]
    offers = [o for o in offers if o != "gig"]
    paid = sum(1 for o in offers if o == "paid")
    focus = offer_focus(conn, creator_id)
    if focus in ("paid", "gifted"):
        return focus
    if brand_id:
        # Same rule as the plan: a paid ask only to a brand likely to pay, while the month's mix has room.
        score = brand_paid_scores(conn, [int(brand_id)], prof["followers"]).get(int(brand_id), 0)
        if score < PAID_MIN_SCORE:
            return "gifted"
    return "paid" if paid < share * (len(offers) + 1) else "gifted"


# ---------------------------------------------------------------------------
# Weekly plan: the goal turns into brands with dates
# ---------------------------------------------------------------------------

PLAN_WEEKS = 4                      # how far ahead the plan goes (this week + 3)
PLAN_DAYS = 7 * PLAN_WEEKS
PLAN_MAX_PER_WEEK = 60
REPLAN_EVERY = timedelta(hours=20)


def weekly_target(goal_cents: int, followers: int, rates: Dict[str, Any]) -> int:
    """Brands to pitch per week for the goal (the Tracker's "Pitch about N brands a week")."""
    return max(1, min(PLAN_MAX_PER_WEEK, round(pitch_math(goal_cents, followers, rates)["pitches"] / 4.3)))


def plan_days(now: datetime, days: int = PLAN_DAYS) -> List[date]:
    """Weekdays in the next ``days`` days, starting today (or tomorrow after 5pm UTC)."""
    start = now.date() + timedelta(days=1 if now.hour >= 17 else 0)
    out = [start + timedelta(days=i) for i in range(days)]
    return [d for d in out if d.weekday() < 5] or [start]


def planned_rows(conn, creator_id: int) -> List[Dict[str, Any]]:
    ensure_tables(conn)
    cur = _cur(conn)
    cur.execute("""SELECT p.brand_id, COALESCE(p.brand_name, b.brand_name) AS brand_name, p.planned_for, p.offer,
                          b.logo_url AS logo, b.category, (b.source = 'meta_ads_library') AS meta_ads
                   FROM creator_pitch_plan p LEFT JOIN pr_brands b ON b.id = p.brand_id
                   WHERE p.creator_id = %s ORDER BY p.planned_for, p.brand_id""", (creator_id,))
    return [dict(r) for r in cur.fetchall()]


def drop_off_niche_plan(conn, creator_id: int, categories: Optional[List[str]] = None) -> int:
    """Remove planned brands outside the creator's niches (category, or Gemini's match_niches tags). Plans made
    before Thanos went strict (Nov 26 2026) held other niches: a travel creator's plan was 65 beauty brands of 71.
    Never fails the caller; returns how many were removed."""
    try:
        if categories is None:
            from services.thanos.profile import load_profile
            categories = load_profile(conn, creator_id).categories
        cats = sorted({str(c).lower() for c in categories or [] if c})
        if not cats:
            return 0
        cur = conn.cursor()
        cur.execute(
            """DELETE FROM creator_pitch_plan p USING pr_brands b
               WHERE p.creator_id = %s AND b.id = p.brand_id
                 AND NOT (LOWER(COALESCE(b.category, '')) = ANY(%s)
                          OR COALESCE(b.match_niches, ARRAY[]::text[]) && %s::text[])""",
            (creator_id, cats, cats),
        )
        n = cur.rowcount or 0
        conn.commit()
        return n
    except Exception as err:  # noqa: BLE001
        print(f"[tracker] off-niche plan cleanup skipped creator={creator_id}: {err}")
        try:
            conn.rollback()
        except Exception:
            pass
        return 0


def _taken_brand_ids(conn, creator_id: int) -> set:
    """Brands already queued, pitched or in a deal: never planned again."""
    cur = conn.cursor()
    cur.execute("""SELECT brand_id FROM polly_autopilot_queue WHERE creator_id = %(c)s
                   UNION SELECT brand_id FROM creator_pipeline WHERE creator_id = %(c)s
                     AND (pitched_at IS NOT NULL OR send_confirmed IS TRUE)
                   UNION SELECT brand_id FROM creator_deals WHERE creator_id = %(c)s AND brand_id IS NOT NULL""",
                {"c": creator_id})
    return {int(r[0]) for r in cur.fetchall() if r[0] is not None}


def plan_week(conn, creator_id: int, brands: List[Dict[str, Any]], now: Optional[datetime] = None) -> Dict[str, Any]:
    """Line up the next PLAN_WEEKS weeks of brands for the goal: ``brands`` are the creator's matches, best first
    (Autopilot's picker). Keeps planned brands still ahead, moves overdue ones forward, fills each week up to the
    weekly target (this week pro rata), and gives each brand a weekday and an offer (paid / gifted, by the mix)."""
    ensure_tables(conn)
    now = now or _now()
    prof = creator_profile(conn, creator_id)
    goal = get_goal(conn, creator_id)
    cents = int(goal["amount_cents"]) if goal else next(
        o["amount_cents"] for o in suggest_goal(prof)["options"] if o["id"] == "suggested")
    target = weekly_target(cents, prof["followers"], own_rates(conn, creator_id))
    share = paid_share(cents, prof["followers"], has_rates=kit_has_rates(conn, creator_id))
    days = plan_days(now)
    taken = _taken_brand_ids(conn, creator_id)
    cur = conn.cursor()
    # Planned brands that got queued or pitched since are done with the plan.
    if taken:
        cur.execute("DELETE FROM creator_pitch_plan WHERE creator_id = %s AND brand_id = ANY(%s)",
                    (creator_id, list(taken)))
    drop_off_niche_plan(conn, creator_id)
    current = planned_rows(conn, creator_id)
    keep = [r for r in current if r["planned_for"] >= days[0]]
    overdue = [r for r in current if r["planned_for"] < days[0]]
    planned_ids = {int(r["brand_id"]) for r in current}
    fresh = []
    for b in brands or []:
        bid = int(b.get("id") or b.get("brand_id") or 0)
        if bid and bid not in taken and bid not in planned_ids:
            fresh.append({"brand_id": bid, "brand_name": b.get("name") or b.get("brand_name")})
            planned_ids.add(bid)
    # Weekly capacity: the goal's weekly number per full week; partial weeks (this one, the last) pro rata.
    weeks: Dict[Tuple[int, int], List[date]] = {}
    for d in days:
        weeks.setdefault(tuple(d.isocalendar()[:2]), []).append(d)
    order = sorted(weeks)
    cap = {w: max(1, round(target * min(5, len(weeks[w])) / 5)) for w in order}  # partial weeks pro rata
    load_day = {d: 0 for d in days}
    load_week = {w: 0 for w in order}
    for r in keep:
        d = r["planned_for"]
        if d in load_day:
            load_day[d] += 1
            load_week[tuple(d.isocalendar()[:2])] += 1
    paid_n = sum(1 for r in keep if r.get("offer") == "paid")
    total_n = len(keep)

    def slot():
        """Earliest week with room, emptiest day in it. None when the whole horizon is full."""
        for w in order:
            if load_week[w] < cap[w]:
                d = min(weeks[w], key=lambda x: (load_day[x], x))
                load_day[d] += 1
                load_week[w] += 1
                return d
        return None

    moving, dropped = [], []
    for r in overdue:
        d = slot()
        if d is None:
            dropped.append(r)
            continue
        moving.append(r)
        cur.execute("UPDATE creator_pitch_plan SET planned_for = %s WHERE creator_id = %s AND brand_id = %s",
                    (d, creator_id, int(r["brand_id"])))
    if dropped:
        cur.execute("DELETE FROM creator_pitch_plan WHERE creator_id = %s AND brand_id = ANY(%s)",
                    (creator_id, [int(r["brand_id"]) for r in dropped]))
    adding = []
    for r in fresh:
        d = slot()
        if d is None:
            break
        adding.append({**r, "planned_for": d})
    offers = allocate_offers(conn, creator_id, [r["brand_id"] for r in adding], share, paid_n, total_n,
                             prof["followers"])
    for r in adding:
        cur.execute("""INSERT INTO creator_pitch_plan (creator_id, brand_id, brand_name, planned_for, offer)
                       VALUES (%s, %s, %s, %s, %s) ON CONFLICT (creator_id, brand_id) DO NOTHING""",
                    (creator_id, r["brand_id"], (r["brand_name"] or "")[:120], r["planned_for"],
                     offers.get(int(r["brand_id"]), "gifted")))
    cur.execute("UPDATE creator_goals SET planned_at = NOW() WHERE creator_id = %s AND month = %s",
                (creator_id, month_key(now)))
    conn.commit()
    return {"target": target, "kept": len(keep), "moved": len(moving), "added": len(adding),
            "planned": len(keep) + len(moving) + len(adding), "capacity": sum(cap.values()), "weeks": len(order)}


def needs_plan(conn, creator_id: int, now: Optional[datetime] = None) -> bool:
    """Re-plan when the coming week is short of brands, at most once every REPLAN_EVERY."""
    ensure_tables(conn)
    now = now or _now()
    cur = conn.cursor()
    cur.execute("SELECT planned_at FROM creator_goals WHERE creator_id = %s AND month = %s",
                (creator_id, month_key(now)))
    row = cur.fetchone()
    last = _aware(row[0]) if row and row[0] else None
    if last and now - last < REPLAN_EVERY:
        return False
    cur.execute("SELECT COUNT(*) FROM creator_pitch_plan WHERE creator_id = %s AND planned_for >= %s",
                (creator_id, plan_days(now)[0]))
    ahead = int(cur.fetchone()[0])
    prof = creator_profile(conn, creator_id)
    goal = get_goal(conn, creator_id)
    if not goal:
        return False
    # Re-plan when less than ~2 weeks of brands are lined up (the rolling horizon tops up week by week).
    return ahead < 2 * weekly_target(int(goal["amount_cents"]), prof["followers"], own_rates(conn, creator_id))


def planned_offer(conn, creator_id: int, brand_id: int) -> Optional[str]:
    try:
        cur = conn.cursor()
        cur.execute("SELECT offer FROM creator_pitch_plan WHERE creator_id = %s AND brand_id = %s",
                    (creator_id, brand_id))
        row = cur.fetchone()
        return row[0] if row else None
    except Exception:
        conn.rollback()
        return None


TRACKER_HREF = "/creator/dashboard/tracker"


# ---------------------------------------------------------------------------
# First run: a new creator's first visit, and the getting-started checklist
# ---------------------------------------------------------------------------

def mark_milestone(conn, creator_id: int, key: str) -> None:
    ensure_tables(conn)
    cur = conn.cursor()
    cur.execute("INSERT INTO creator_milestones (creator_id, key) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                (creator_id, key))
    conn.commit()


def touch_milestone(conn, creator_id: int, key: str) -> None:
    """Like mark_milestone, but moves the time forward (for repeating notes: last shown at)."""
    ensure_tables(conn)
    cur = conn.cursor()
    cur.execute("""INSERT INTO creator_milestones (creator_id, key) VALUES (%s, %s)
                   ON CONFLICT (creator_id, key) DO UPDATE SET at = NOW()""", (creator_id, key))
    conn.commit()


def milestone_at(conn, creator_id: int, key: str) -> Optional[datetime]:
    ensure_tables(conn)
    cur = conn.cursor()
    cur.execute("SELECT at FROM creator_milestones WHERE creator_id = %s AND key = %s", (creator_id, key))
    row = cur.fetchone()
    return _aware(row[0]) if row else None


def milestones(conn, creator_id: int) -> set:
    ensure_tables(conn)
    cur = conn.cursor()
    cur.execute("SELECT key FROM creator_milestones WHERE creator_id = %s", (creator_id,))
    return {r[0] for r in cur.fetchall()}


def has_pitched(conn, creator_id: int) -> bool:
    """Any pitch ever sent: from Autopilot / Send for me, or logged as sent by hand."""
    cur = conn.cursor()
    cur.execute("""SELECT EXISTS (SELECT 1 FROM polly_autopilot_queue WHERE creator_id = %(c)s AND sent_at IS NOT NULL)
                   OR EXISTS (SELECT 1 FROM creator_pipeline WHERE creator_id = %(c)s
                              AND (pitched_at IS NOT NULL OR send_confirmed IS TRUE))""", {"c": creator_id})
    row = cur.fetchone()
    return bool(row and row[0])


def has_drafted(conn, creator_id: int) -> bool:
    """Polly has written at least one pitch for this creator (polly_drafts)."""
    cur = conn.cursor()
    cur.execute("SELECT to_regclass('polly_drafts') IS NOT NULL")
    row = cur.fetchone()
    if not (row and row[0]):
        return False
    cur.execute("SELECT EXISTS (SELECT 1 FROM polly_drafts WHERE creator_id = %s)", (creator_id,))
    row = cur.fetchone()
    return bool(row and row[0])


def in_first_run(conn, creator_id: int, notes: Optional[Dict[str, Any]] = None) -> bool:
    """Until the creator picks how to start (or sends a pitch), Polly shows the welcome instead of notes."""
    try:
        # Explored while being verified, now verified: the welcome comes back once ("You're verified").
        from services.verification import needs_verified_welcome
        if needs_verified_welcome(conn, creator_id):
            return True
        if (notes or {}).get("first_run_done"):
            return False
        # Stored as a milestone (not only in thread notes): the pitch-writing turn that starts right after the
        # choice saves the thread with its own copy of the notes, which would drop a notes-only flag.
        if "first_run_done" in milestones(conn, creator_id):
            return False
        # Pro and trial creators run on Autopilot: its setup and Polly's recap replace the welcome's two choices.
        cur = conn.cursor()
        cur.execute("SELECT subscription_tier FROM creators WHERE id = %s", (creator_id,))
        row = cur.fetchone()
        tier = (row.get("subscription_tier") if isinstance(row, dict) else row[0]) if row else None
        if tier == "pro":
            return False
        # A creator who already has a pitch drafted is past the welcome, even if it went out through their mail
        # app (not counted by has_pitched) or hasn't gone out yet. Treating them as new hid their pitches behind
        # the welcome and dropped every email link ("Send my <brand> pitch") on arrival.
        if has_drafted(conn, creator_id):
            return False
        return not has_pitched(conn, creator_id)
    except Exception:
        conn.rollback()
        return False


def first_run_payload(conn, creator_id: int, now: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
    """The welcome: goal, this week's lined-up brands (teaser), and the plan in plain words."""
    now = now or _now()
    drop_off_niche_plan(conn, creator_id)
    rows = [r for r in planned_rows(conn, creator_id) if r["planned_for"] >= now.date()]
    if not rows:
        return None
    prof = creator_profile(conn, creator_id)
    goal = get_goal(conn, creator_id)
    cents = int(goal["amount_cents"]) if goal else next(
        o["amount_cents"] for o in suggest_goal(prof)["options"] if o["id"] == "suggested")
    rates = own_rates(conn, creator_id)
    m = pitch_math(cents, prof["followers"], rates)
    hot = _hot_today(conn, creator_id) or {}
    hot_id = int(hot["brand_id"]) if hot.get("brand_id") else None
    week_end = now.date() + timedelta(days=7)
    this_week = [r for r in rows if r["planned_for"] < week_end]
    # The hot pick leads (its own product section), then Thanos order for this creator; planned brands Thanos
    # would no longer pick keep their plan order at the end.
    cards = _thanos_cards(conn, creator_id, [int(r["brand_id"]) for r in rows])
    order = {bid: i for i, bid in enumerate(cards)}
    ordered = sorted(rows, key=lambda r: (int(r["brand_id"]) != hot_id, order.get(int(r["brand_id"]), len(order))))
    from services.brand_names import clean_brand_name
    brands = []
    niches = [str(n).lower() for n in (prof.get("niches") or []) if n]
    for r in ordered[:WELCOME_BRANDS]:
        bid = int(r["brand_id"])
        cat = (r.get("category") or "").replace("_", " ")
        card = cards.get(bid) or {}
        niche = matched_niche(r.get("category"), card.get("match_niches"), niches)
        brands.append({
            "match_niche": niche,
            "tags": welcome_tags(r.get("category"), card.get("match_niches"), niche),
            "why": welcome_why(card, niche, hot.get("reason") if bid == hot_id else None),
            "about": welcome_about(card.get("description")),
            "brand_id": bid, "brand_name": clean_brand_name(r.get("brand_name")) or "Brand", "logo": r.get("logo"),
            "offer": r.get("offer") or "gifted", "hot": bid == hot_id, "meta_ads": bool(r.get("meta_ads")),
            "works_with_creators": _works_with_creators(cards.get(bid)),
            "reply_band": (cards.get(bid) or {}).get("reply_band"),
            "category": cat or None,
            "reason": hot.get("reason") if bid == hot_id else (f"Fits your {cat} content" if cat else "Fits your content"),
        })
    balance = free_balance(conn, creator_id, prof)
    return {
        "goal_cents": cents, "goal_set": bool(goal), "month": datetime(now.year, now.month, 1).strftime("%B"),
        "per_week": weekly_target(cents, prof["followers"], rates),
        "this_week": len(this_week), "planned_total": len(rows),
        "reply_one_in": max(1, round(1 / m["reply_rate"])) if m["reply_rate"] else None,
        "deal_one_in": max(1, round(1 / m["deal_rate"])) if m["deal_rate"] else None,
        "niches": prof.get("niches") or [],
        "brands": brands,
        "free_left": None if balance is None else balance["left"],
        "is_pro": bool(prof.get("is_pro")),
        "first_name": _first_name(conn, creator_id),
        # 'free' when they picked "Do it yourself" on the start choice screen: the welcome leads with their matches.
        "start_choice": _start_choice(conn, creator_id),
        "start_pick": _start_pick(conn, creator_id),
        "verified": not _unverified(conn, creator_id),
        "back_verified": _back_verified(conn, creator_id),
    }


def _back_verified(conn, creator_id: int) -> bool:
    from services.verification import EXPLORED, needs_verified_welcome
    if _unverified(conn, creator_id):
        mark_milestone(conn, creator_id, EXPLORED)  # saw the welcome while being verified
        return False
    return needs_verified_welcome(conn, creator_id)


def _unverified(conn, creator_id: int) -> bool:
    from services.verification import is_unverified
    return is_unverified(conn, creator_id)


def _start_pick(conn, creator_id: int) -> Optional[str]:
    try:
        from services.start_choice import picked
        return picked(conn.cursor(), creator_id)
    except Exception:  # noqa: BLE001
        conn.rollback()
        return None


def _start_choice(conn, creator_id: int) -> Optional[str]:
    """'matches_first' (version 2), or the version 1 pick 'trial' / 'free'."""
    try:
        from services.start_choice import journey
        return journey(conn.cursor(), creator_id)
    except Exception:  # noqa: BLE001
        conn.rollback()
        return None


WELCOME_BRANDS = 24  # the welcome lists 3 and "+N more matched brands" opens the rest


def matched_niche(category: Optional[str], tags: Any, niches: List[str]) -> Optional[str]:
    """Which of the creator's niches this brand is in: its category, else a Gemini tag (match_niches)."""
    cat = str(category or "").lower()
    if cat and cat in niches:
        return cat
    for tag in tags or []:
        if str(tag).lower() in niches:
            return str(tag).lower()
    return cat or None


def welcome_tags(category: Optional[str], tags: Any, niche: Optional[str]) -> List[str]:
    """Up to 2 labels for a welcome row ("Travel • Fashion"): the niche it matched first, then its other niches."""
    out: List[str] = []
    for value in [niche, category, *(tags or [])]:
        label = str(value or "").replace("_", " ").strip().capitalize()
        if label and label != "Other" and label not in out:
            out.append(label)
    return out[:2]


def welcome_about(description: Any, limit: int = 220) -> str:
    """The brand in a sentence or two for the welcome card's tap-to-open line: whole sentences up to `limit`."""
    text = re.sub(r"\s+", " ", str(description or "")).strip()
    if not text:
        return ""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    if end >= 60:
        return cut[:end + 1]
    return cut[:cut.rfind(" ")].rstrip(",;:") + "…"


def welcome_why(card: Dict[str, Any], niche: Optional[str], hot_reason: Optional[str] = None) -> str:
    """One true line under a welcome brand card: real evidence first (replies, recruiting, gifting), then what
    they sell, then the niche. Never invented."""
    if hot_reason:
        return str(hot_reason)[:70]
    reason = str(card.get("reply_reason") or "")
    if reason and not reason.startswith("Fits your"):
        return reason
    where = f"your {niche} content" if niche else "your content"
    hero = re.sub(r"\s+", " ", str(card.get("hero_product") or "")).strip()
    if hero and len(hero) <= 36:
        return f"Their {hero} fits {where}"
    return f"Fits {where}"


def _thanos_cards(conn, creator_id: int, ids: List[int]) -> Dict[int, Dict[str, Any]]:
    """Thanos cards for the planned brands, best first (dict keeps the order). {} on any failure."""
    if not ids:
        return {}
    try:
        from services.thanos import score_brands
        return {int(c["id"]): c for c in score_brands(conn, creator_id, ids, surface="plan").brands}
    except Exception as err:  # noqa: BLE001
        print(f"[tracker] welcome order skipped creator={creator_id}: {err}")
        return {}


def _works_with_creators(card: Optional[Dict[str, Any]]) -> bool:
    """Seen working with creators: confirmed gifting or creator-style ads."""
    card = card or {}
    return bool(card.get("gifting_confirmed") or card.get("ugc_style"))


def _first_name(conn, creator_id: int) -> str:
    """The creator's first name for 'Hi Ana': their account's first name, else the first word of their kit's
    display name. Never the handle."""
    try:
        cur = _cur(conn)
        cur.execute("""SELECT u.first_name, c.kit_theme->>'display_name' AS display_name
                       FROM creators c JOIN users u ON u.id = c.user_id WHERE c.id = %s""", (creator_id,))
        row = cur.fetchone() or {}
        for raw in (row.get("first_name"), row.get("display_name")):
            name = str(raw or "").strip().split(" ")[0]
            if name and any(ch.isalpha() for ch in name) and "@" not in name:
                return name[:30]
    except Exception:
        conn.rollback()
    return ""


def getting_started(conn, creator_id: int) -> Dict[str, Any]:
    """Checklist under the goal bar: goal set, first pitch sent, calendar seen. Hidden once all three are done."""
    done = milestones(conn, creator_id)
    steps = {
        "goal": bool(get_goal(conn, creator_id)),
        "pitched": has_pitched(conn, creator_id),
        "calendar": "calendar_seen" in done,
    }
    return {**steps, "done": sum(steps.values()), "total": len(steps),
            "show": not all(steps.values()) and "checklist_hidden" not in done}


def goal_plan_message(conn, creator_id: int, now: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
    """Polly's "here's your plan" message right after a goal is set: the goal in plain words, this week's
    brands day by day, and ONE next step that fits the creator (Autopilot on / paused / free credits)."""
    now = now or _now()
    ahead = [r for r in planned_rows(conn, creator_id) if r["planned_for"] >= now.date()]
    rows = [r for r in ahead if r["planned_for"] < now.date() + timedelta(days=7)] or ahead[:10]
    if not rows:
        return None
    later = len(ahead) - len(rows)
    weeks_ahead = len({r["planned_for"].isocalendar()[:2] for r in ahead})
    prof = creator_profile(conn, creator_id)
    goal = get_goal(conn, creator_id) or {}
    cents = int(goal.get("amount_cents") or 0)
    rates = own_rates(conn, creator_id)
    m = pitch_math(cents, prof["followers"], rates)
    per_week = weekly_target(cents, prof["followers"], rates)
    days: List[Dict[str, Any]] = []
    for r in rows:
        d = r["planned_for"]
        if not days or days[-1]["date"] != d.isoformat():
            days.append({"date": d.isoformat(), "label": "Today" if d == now.date() else _fmt_day(d), "brands": []})
        days[-1]["brands"].append({"brand_id": int(r["brand_id"]), "brand_name": r.get("brand_name") or "Brand",
                                   "offer": r.get("offer") or "gifted", "meta_ads": bool(r.get("meta_ads"))})
    paid_n = sum(1 for r in rows if r.get("offer") == "paid")
    first_ids = [int(r["brand_id"]) for r in rows]
    balance = free_balance(conn, creator_id, prof)
    tracker = {"id": "open_tracker", "label": "See it on my calendar", "action": "link", "href": TRACKER_HREF}
    if balance is not None:
        left = int(balance["left"])
        mode = "free"
        if left:
            note = (f"You have {left} free pitch{'es' if left != 1 else ''} this month. Let's start with the "
                    f"top {'one' if left == 1 else left}. Pro sends the rest of the week for you.")
            chips = [{"id": "pitch_all", "label": f"Write my first {'pitch' if left == 1 else f'{left} pitches'}",
                      "action": "pitch_batch", "brand_ids": first_ids[:min(left, 3)]}, tracker]
        else:
            note = "Your free pitches are used this month. On Pro I send this whole plan from your Gmail."
            chips = [{"id": "unlock_pro", "label": "Send my plan with Pro", "action": "unlock_pro"}, tracker]
    elif _autopilot_on(conn, creator_id):
        mode = "autopilot_on"
        note = "Autopilot sends them from your Gmail on these days and follows up for you. Nothing to do."
        chips = [tracker]
    else:
        mode = "autopilot_off"
        note = "Turn on Autopilot and I send them from your Gmail on these days, with follow-ups."
        chips = [{"id": "autopilot", "label": "Turn on Autopilot", "action": "autopilot"},
                 {"id": "pitch_all", "label": "Write today's pitches", "action": "pitch_batch",
                  "brand_ids": first_ids[:3]}, tracker]
    month = datetime(now.year, now.month, 1).strftime("%B")
    content = (f"Here's your plan for **{_money_text(cents)}** in {month}: pitch about **{per_week} brands a week**. "
               f"I lined up {'the next ' + str(weeks_ahead) + ' weeks' if weeks_ahead > 1 else 'this week'} for you.")
    return {
        "role": "assistant",
        "kind": "goal_plan",
        "content": content,
        "goal_plan": {
            "amount_cents": cents, "month": month, "per_week": per_week, "deals": m["deals"],
            "avg_deal_cents": m["avg_deal_cents"],
            "reply_one_in": max(1, round(1 / m["reply_rate"])) if m["reply_rate"] else None,
            "deal_one_in": max(1, round(1 / m["deal_rate"])) if m["deal_rate"] else None,
            "planned": len(rows), "paid": paid_n, "gifted": len(rows) - paid_n,
            "later": later, "weeks_ahead": weeks_ahead,
            "days": days, "mode": mode, "note": note,
        },
        "task_chips": chips,
    }


def _money_text(cents: int) -> str:
    return f"${int(round((cents or 0) / 100)):,}"


def post_goal_plan(conn, creator_id: int, now: Optional[datetime] = None) -> bool:
    """Append the plan to Polly's chat (replacing an earlier plan message from today, if the goal was edited)."""
    from services.polly_memory import load_thread, save_thread
    thread = load_thread(conn, creator_id)
    if in_first_run(conn, creator_id, thread.get("notes") or {}):
        return False  # the first-run welcome lays the plan out instead
    msg = goal_plan_message(conn, creator_id, now)
    if not msg:
        return False
    today = (now or _now()).date().isoformat()
    msg["at"] = (now or _now()).isoformat()
    messages = [x for x in (thread.get("messages") or [])
                if not (x.get("kind") == "goal_plan" and str(x.get("at") or "")[:10] == today)]
    messages.append(msg)
    save_thread(conn, creator_id, messages, thread.get("suggested_brands") or [], notes=thread.get("notes") or {})
    return True


def _autopilot_on(conn, creator_id: int) -> bool:
    try:
        cur = conn.cursor()
        cur.execute("SELECT enabled FROM polly_autopilot WHERE creator_id = %s", (creator_id,))
        row = cur.fetchone()
        return bool(row and row[0])
    except Exception:
        conn.rollback()
        return False


def _manual_pitches(conn, creator_id: int) -> List[Dict[str, Any]]:
    cur = _cur(conn)
    cur.execute("""SELECT DISTINCT ON (cp.brand_id) cp.brand_id, b.brand_name, b.logo_url AS logo, b.category,
                          COALESCE(cp.pitched_at, cp.created_at) AS pitched_at, cp.follow_up_count, cp.followup_count,
                          cp.expected_delivery, cp.content_deadline
                   FROM creator_pipeline cp JOIN pr_brands b ON b.id = cp.brand_id
                   WHERE cp.creator_id = %s AND (cp.pitched_at IS NOT NULL OR cp.send_confirmed IS TRUE)
                   ORDER BY cp.brand_id, cp.id DESC""", (creator_id,))
    rows = [dict(r) for r in cur.fetchall()]
    # Pitches sent before sends marked the pipeline (Polly's Gmail send, "Did it send? Yes"): the pitch_sent event
    # is the record, so they show as pitched too.
    have = {int(r["brand_id"]) for r in rows}
    cur.execute("""SELECT DISTINCT ON (e.brand_id) e.brand_id, b.brand_name, b.logo_url AS logo, b.category,
                          e.occurred_at AS pitched_at, 0 AS follow_up_count, 0 AS followup_count,
                          NULL::timestamp AS expected_delivery, NULL::timestamp AS content_deadline
                   FROM polly_timeline_events e JOIN pr_brands b ON b.id = e.brand_id
                   WHERE e.creator_id = %s AND e.event_type = 'pitch_sent' AND e.brand_id IS NOT NULL
                   ORDER BY e.brand_id, e.occurred_at""", (creator_id,))
    rows += [dict(r) for r in cur.fetchall() if int(r["brand_id"]) not in have]
    return rows


def _reply_events(conn, creator_id: int) -> Dict[int, Dict[str, Any]]:
    cur = _cur(conn)
    cur.execute("""SELECT DISTINCT ON (brand_id) brand_id, event_type, occurred_at FROM polly_timeline_events
                   WHERE creator_id = %s AND brand_id IS NOT NULL AND event_type = ANY(%s)
                   ORDER BY brand_id, occurred_at DESC""", (creator_id, list(REPLY_EVENTS)))
    return {int(r["brand_id"]): dict(r) for r in cur.fetchall()}


def _kit_views(conn, creator_id: int) -> Dict[int, int]:
    cur = _cur(conn)
    cur.execute("""SELECT brand_id, COUNT(*) AS n FROM polly_timeline_events
                   WHERE creator_id = %s AND event_type = 'portfolio_viewed' AND brand_id IS NOT NULL
                   GROUP BY brand_id""", (creator_id,))
    return {int(r["brand_id"]): int(r["n"]) for r in cur.fetchall()}


def _kit_view_events(conn, creator_id: int, since: datetime) -> List[Dict[str, Any]]:
    """Each time a brand opened the creator's media kit (tracked ?ref= link), newest first."""
    cur = _cur(conn)
    cur.execute("""SELECT e.brand_id, COALESCE(b.brand_name, e.event_data->>'brand_name') AS brand_name, e.occurred_at
                   FROM polly_timeline_events e LEFT JOIN pr_brands b ON b.id = e.brand_id
                   WHERE e.creator_id = %s AND e.event_type = 'portfolio_viewed' AND e.brand_id IS NOT NULL
                     AND e.occurred_at >= %s
                   ORDER BY e.occurred_at DESC LIMIT 300""", (creator_id, since))
    return [dict(r) for r in cur.fetchall()]


def _ago_label(at: datetime, now: datetime) -> str:
    days = (now.date() - at.date()).days
    if days <= 0:
        return "today"
    if days == 1:
        return "yesterday"
    return at.strftime("%a") if days < 7 else _fmt_day(at)


def _deals(conn, creator_id: int) -> List[Dict[str, Any]]:
    cur = _cur(conn)
    cur.execute("""SELECT d.*, b.logo_url AS logo FROM creator_deals d LEFT JOIN pr_brands b ON b.id = d.brand_id
                   WHERE d.creator_id = %s ORDER BY d.updated_at DESC LIMIT 300""", (creator_id,))
    return [dict(r) for r in cur.fetchall()]


def _hot_today(conn, creator_id: int) -> Optional[Dict[str, Any]]:
    try:
        from services.hot_brands import hot_brand_today
        return hot_brand_today(conn, creator_id)
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        return None


def free_balance(conn, creator_id: int, profile: Dict[str, Any]) -> Optional[Dict[str, int]]:
    """None on Pro. Free: the same monthly credit balance Polly's send gate uses (3 brands a month)."""
    if profile.get("is_pro"):
        return None
    try:
        from pr_crm_routes import get_creator_unlock_balance
        bal = get_creator_unlock_balance(creator_id, conn=conn) or {}
        if bal.get("is_unlimited"):
            return None
        limit = int(bal.get("limit") if bal.get("limit") is not None else FREE_MONTHLY_PITCHES)
        left = int(bal.get("remaining") if bal.get("remaining") is not None else limit)
        return {"left": max(0, left), "limit": limit}
    except Exception as err:
        print(f"[tracker] balance fallback creator={creator_id}: {err}")
        try:
            conn.rollback()
        except Exception:
            pass
        return {"left": FREE_MONTHLY_PITCHES, "limit": FREE_MONTHLY_PITCHES}


def _deal_next(deal: Dict[str, Any], now: datetime) -> Dict[str, Any]:
    stage, kind = deal.get("stage"), deal.get("deal_type")
    due = deal.get("due_date")
    if stage == "replied":
        return {"label": "Answer their question", "your_move": True, "action": "answer"}
    if stage == "offered" and kind == "gifted":
        return {"label": "Send your shipping address", "your_move": True, "action": "address"}
    if stage == "negotiating":
        return {"label": "Answer with your rate", "your_move": True, "action": "answer"}
    if stage == "booked":
        if due:
            return {"label": f"Draft due {_fmt_day(due)}", "date": str(due), "your_move": _aware(due) <= now + timedelta(days=2)}
        return {"label": "Agree the delivery date", "your_move": True, "action": "date"}
    if stage == "shipped":
        return {"label": "Box on its way", "your_move": False}
    if stage == "arrived":
        return {"label": "Film and post your video", "your_move": True, "action": "post"}
    if stage == "posted" and kind == "gifted":
        posted = _aware(deal.get("posted_at"))
        if posted and now - posted >= timedelta(days=3):
            return {"label": "Ask them to run it as an ad", "your_move": True, "action": "ad_usage"}
        return {"label": "Posted", "your_move": False}
    if stage == "posted":
        pay = deal.get("payment_due")
        return {"label": f"Payment due {_fmt_day(pay)}" if pay else "Waiting for payment", "date": str(pay) if pay else None,
                "your_move": bool(pay and _aware(pay) < now)}
    if stage == "paid":
        return {"label": f"Paid {_fmt_day(deal.get('paid_at'))}", "your_move": False}
    return {"label": deal.get("closed_reason") or "Closed", "your_move": False}


def build_tracker(conn, creator_id: int, now: Optional[datetime] = None) -> Dict[str, Any]:
    ensure_tables(conn)
    now = now or _now()
    profile = creator_profile(conn, creator_id)
    m_start, m_end = month_bounds(now)

    deals = _deals(conn, creator_id)
    deal_by_brand = {int(d["brand_id"]): d for d in deals if d.get("brand_id")}
    replies = _reply_events(conn, creator_id)
    views = _kit_views(conn, creator_id)
    hot = _hot_today(conn, creator_id)
    hot_id = int(hot["brand_id"]) if hot and hot.get("brand_id") else None
    balance = free_balance(conn, creator_id, profile)
    left = None if balance is None else balance["left"]

    cards: Dict[int, Dict[str, Any]] = {}
    calendar: List[Dict[str, Any]] = []
    autopilot_on = _autopilot_on(conn, creator_id)

    def _mark_sent(c, *when):
        for w in when:
            w = _aware(w) if w else None
            if w and (not c.get("_last_sent") or w > c["_last_sent"]):
                c["_last_sent"] = w

    def card(bid, name, logo=None, category=None):
        c = cards.get(bid)
        if not c:
            c = cards[bid] = {"brand_id": bid, "brand_name": name or "Brand", "logo": logo, "category": category,
                              "type": "gifted", "value_cents": None, "column": "lined_up", "next": {},
                              "kit_views": views.get(bid, 0), "hot": bid == hot_id, "locked": False}
        return c

    # Autopilot queue: lined up, pitched, followed up (+ calendar).
    lined: List[Dict[str, Any]] = []
    for q in _queue_rows(conn, creator_id):
        bid = int(q["brand_id"]) if q.get("brand_id") else None
        if not bid:
            continue
        meta = q.get("pitch_meta") if isinstance(q.get("pitch_meta"), dict) else {}
        c = card(bid, q.get("brand_name"), q.get("logo"), q.get("category"))
        c["type"] = pitch_offer(meta, q.get("body"))
        if q.get("sent_at"):
            fu = int(q.get("followups_sent") or 0)
            col = "followed_up" if fu else "pitched"
            if c["column"] in ("lined_up", "pitched"):
                c["column"] = col
                due = q.get("followup_due_at") if q.get("followup_status") in ("scheduled", "headsup") else None
                c["next"] = ({"label": f"Follow-up {_fmt_day(due)}", "date": _aware(due).date().isoformat()} if due
                             else {"label": "Waiting for a reply"})
            sent = _aware(q["sent_at"])
            _mark_sent(c, sent, q.get("followup_sent_at"))
            calendar.append({"date": sent.date().isoformat(), "kind": "sent", "brand_id": bid,
                             "brand_name": c["brand_name"], "label": "Pitch sent"})
            if q.get("followup_status") in ("scheduled", "headsup") and q.get("followup_due_at"):
                fd = _aware(q["followup_due_at"])
                calendar.append({"date": fd.date().isoformat(), "kind": "fu", "brand_id": bid,
                                 "brand_name": c["brand_name"], "label": f"Follow-up {fu + 1}"})
            if q.get("followup_sent_at"):
                fs = _aware(q["followup_sent_at"])
                calendar.append({"date": fs.date().isoformat(), "kind": "fu", "brand_id": bid,
                                 "brand_name": c["brand_name"], "label": "Follow-up sent"})
        elif c["column"] == "lined_up":
            when = _aware(q.get("scheduled_for"))
            if q.get("status") == "draft":
                c["next"] = {"label": "Pitch ready to check", "your_move": not autopilot_on}
            elif when and when < now - timedelta(hours=1):
                # Past its slot: paused Autopilot (or a send that failed and waits for the next run).
                c["next"] = {"label": "Autopilot paused" if not autopilot_on else "Sending next"}
                when = None
            else:
                c["next"] = {"label": f"Pitch {_fmt_day(when)}" if when else "Pitch being written",
                             "date": when.date().isoformat() if when else None}
            lined.append(c)
            if when:
                calendar.append({"date": when.date().isoformat(), "kind": "sched", "brand_id": bid,
                                 "brand_name": c["brand_name"], "label": f"Pitch {when.strftime('%H:%M')}",
                                 "hot": bid == hot_id})

    # Pitches sent with Polly (Send for me / Open email) that aren't in the Autopilot queue.
    for p in _manual_pitches(conn, creator_id):
        bid = int(p["brand_id"])
        c = card(bid, p.get("brand_name"), p.get("logo"), p.get("category"))
        if c["column"] == "lined_up":
            c["column"] = "followed_up" if int(p.get("followup_count") or p.get("follow_up_count") or 0) else "pitched"
            c["next"] = {"label": "Waiting for a reply"}
            if p.get("pitched_at"):
                _mark_sent(c, p.get("pitched_at"))
                calendar.append({"date": _aware(p["pitched_at"]).date().isoformat(), "kind": "sent", "brand_id": bid,
                                 "brand_name": c["brand_name"], "label": "Pitch sent"})
        for col, kind, label in (("expected_delivery", "ship", "Box arrives"), ("content_deadline", "post", "Post video")):
            if p.get(col):
                calendar.append({"date": _aware(p[col]).date().isoformat(), "kind": kind, "brand_id": bid,
                                 "brand_name": c["brand_name"], "label": label})

    # Replies logged before deals existed (check-ins): replied, or closed when they passed.
    for bid, ev in replies.items():
        if bid in deal_by_brand:
            continue
        c = cards.get(bid) or card(bid, _brand_name(conn, bid))
        if ev["event_type"] == "brand_replied_rejected":
            c["column"], c["next"] = "closed", {"label": "They passed"}
        else:
            c["column"] = "replied"
            c["next"] = {"label": "Tell me what they offered", "your_move": True, "action": "replied"}

    # Kit opens: the strongest "it's working" signal. A pitched brand that opened the kit is the moment to follow
    # up (the creator's move, unless Autopilot already has the follow-up scheduled); each open is on the calendar.
    fu_scheduled = {int(q["brand_id"]) for q in _queue_rows(conn, creator_id)
                    if q.get("brand_id") and q.get("followup_status") in ("scheduled", "headsup")}
    for bid, c in cards.items():
        n = int(c.get("kit_views") or 0)
        if n and c["column"] in ("pitched", "followed_up"):
            opens = _followup_opens(c, now)
            if opens:
                # Dec 2026: opens usually come the day of the pitch; "follow up now" there was a dead tap
                # (Polly answers "too soon"). Say when it opens instead.
                c["next"] = {"label": f"Opened your kit{' ' + str(n) + '×' if n > 1 else ''} · follow-up "
                                      f"{_fmt_day(opens)}", "date": opens.date().isoformat()}
            else:
                c["next"] = {"label": f"Opened your kit{' ' + str(n) + '×' if n > 1 else ''} · follow up now",
                             "your_move": bid not in fu_scheduled, "action": "followup"}
    view_events = _kit_view_events(conn, creator_id, now - timedelta(days=30))
    seen_day = {}
    for e in view_events:
        at = _aware(e["occurred_at"])
        key = (at.date().isoformat(), int(e["brand_id"]))
        seen_day[key] = seen_day.get(key, 0) + 1
    for (day_iso, bid), n in seen_day.items():
        name = next((e.get("brand_name") for e in view_events if int(e["brand_id"]) == bid), None) or "A brand"
        calendar.append({"date": day_iso, "kind": "view", "brand_id": bid, "brand_name": name,
                         "label": f"Opened your kit{' ' + str(n) + '×' if n > 1 else ''}"})
    recent: Dict[int, Dict[str, Any]] = {}
    for e in view_events:
        at = _aware(e["occurred_at"])
        if now - at > timedelta(days=7):
            continue
        bid = int(e["brand_id"])
        r = recent.setdefault(bid, {"brand_id": bid, "brand_name": e.get("brand_name") or "A brand", "count": 0,
                                    "last_at": at.isoformat(), "when": _ago_label(at, now),
                                    "replied": bid in replies or bid in deal_by_brand})
        opens = _followup_opens(cards.get(bid) or {}, now)
        if opens:
            r["followup_on"] = _fmt_day(opens)  # the Tracker shows this instead of a Follow up link
        r["count"] += 1
    recent_views = sorted(recent.values(), key=lambda r: r["last_at"], reverse=True)
    opened_month = len({int(e["brand_id"]) for e in view_events if _aware(e["occurred_at"]) >= m_start})

    # Deals win: they're what the creator told us.
    for d in deals:
        bid = int(d["brand_id"]) if d.get("brand_id") else -int(d["id"])
        c = cards.get(bid) or card(bid, d.get("brand_name"), d.get("logo"))
        c.update({"type": d.get("deal_type") or c["type"], "value_cents": d.get("value_cents"),
                  "column": STAGE_COLUMN.get(d.get("stage"), "replied"), "deal_id": d["id"], "stage": d.get("stage"),
                  "next": _deal_next(d, now)})
        for col, kind, label in (("due_date", "due", "Draft due"), ("payment_due", "pay", "Payment due")):
            if d.get(col) and d.get("stage") not in ("paid", "closed"):
                calendar.append({"date": _aware(d[col]).date().isoformat(), "kind": kind, "brand_id": bid,
                                 "brand_name": c["brand_name"], "label": label})

    # This week's plan: brands Polly lined up for the goal that aren't queued or pitched yet.
    for r in planned_rows(conn, creator_id):
        bid = int(r["brand_id"])
        if bid in cards:
            continue
        c = card(bid, r.get("brand_name"), r.get("logo"), r.get("category"))
        c["type"] = r.get("offer") or "gifted"
        c["planned"] = True
        day_ = r["planned_for"]
        if day_ < now.date():
            c["next"] = {"label": "Pitch when you're ready"}
        else:
            c["next"] = {"label": f"Pitch {_fmt_day(day_)}", "date": day_.isoformat()}
            calendar.append({"date": day_.isoformat(), "kind": "sched", "brand_id": bid,
                             "brand_name": c["brand_name"], "label": "Planned pitch", "hot": bid == hot_id})
        lined.append(c)

    # Hot brand of the day: on the board even when it isn't queued (free creators).
    if hot and hot_id and hot_id not in cards:
        c = card(hot_id, hot.get("brand_name"), hot.get("logo"))
        c["next"] = {"label": "Hot today: pitch ready"}
        lined.insert(0, c)
    if hot and hot_id:
        cards[hot_id]["hot_reason"] = hot.get("reason")
        if not any(e.get("hot") for e in calendar):
            calendar.append({"date": now.date().isoformat(), "kind": "hot", "brand_id": hot_id,
                             "brand_name": cards[hot_id]["brand_name"], "label": "Hot today", "hot": True})

    for c in cards.values():
        c.pop("_last_sent", None)  # internal: a datetime, not for the payload

    # Free plan: lined-up brands beyond the remaining free pitches show as locked ("Sends on Pro").
    if left is not None:
        for i, c in enumerate([c for c in cards.values() if c["column"] == "lined_up"]):
            if i >= left:
                c["locked"] = True

    columns = []
    for col_id, label in COLUMNS:
        items = [c for c in cards.values() if c["column"] == col_id]
        items.sort(key=lambda c: (not c.get("hot"), not (c.get("next") or {}).get("your_move"),
                                  (c.get("next") or {}).get("date") or "9999"))
        columns.append({"id": col_id, "label": label, "count": len(items), "cards": items})
    closed = [c for c in cards.values() if c["column"] == "closed"]

    # Goal progress: paid deals paid this month + gifted products received or posted this month.
    paid = gifted = pipeline = 0
    negotiating_n = booked_n = 0
    replied_month = 0
    for d in deals:
        v = int(d.get("value_cents") or 0)
        paid_at, got = _aware(d.get("paid_at")), _aware(d.get("arrived_at") or d.get("posted_at"))
        if d.get("deal_type") in ("paid", "gig") and paid_at and m_start <= paid_at < m_end:
            paid += v
        elif d.get("deal_type") == "gifted" and got and m_start <= got < m_end:
            gifted += v
        if d.get("stage") == "negotiating":
            negotiating_n += 1
            pipeline += v
        if d.get("stage") in ("booked", "shipped", "arrived", "posted", "paid"):
            booked_n += 1
            if d.get("deal_type") != "gifted" and d.get("stage") != "paid":
                pipeline += v
        off = _aware(d.get("offered_at") or d.get("created_at"))
        if off and m_start <= off < m_end:
            replied_month += 1
    for bid, ev in replies.items():
        occ = _aware(ev.get("occurred_at"))
        if bid not in deal_by_brand and occ and m_start <= occ < m_end:
            replied_month += 1
    pitched_month = sum(1 for e in calendar if e["kind"] == "sent" and e["date"] >= m_start.date().isoformat()
                        and e["date"] < m_end.date().isoformat())

    goal = get_goal(conn, creator_id)
    suggestion = suggest_goal(profile)
    goal_cents = int(goal["amount_cents"]) if goal else next(
        o["amount_cents"] for o in suggestion["options"] if o["id"] == suggestion["recommended"])
    math_ = pitch_math(goal_cents, profile["followers"], own_rates(conn, creator_id))

    window_start = (now - timedelta(days=14)).date().isoformat()
    window_end = (now + timedelta(days=PLAN_DAYS + 7)).date().isoformat()
    calendar = sorted([e for e in calendar if window_start <= e["date"] <= window_end],
                      key=lambda e: (e["date"], not e.get("hot"), e["kind"]))
    your_move = [c for c in cards.values() if (c.get("next") or {}).get("your_move")]

    return {
        "month": month_key(now),
        "days_left": max(0, (m_end - now).days),
        "is_pro": bool(profile.get("is_pro")),
        "goal": {
            "set": bool(goal), "amount_cents": goal_cents, "source": (goal or {}).get("source", "default"),
            "paid_cents": paid, "gifted_cents": gifted, "total_cents": paid + gifted, "pipeline_cents": pipeline,
            "math": math_,
            "paid_share": paid_share(goal_cents, profile["followers"]),
            "weekly_target": weekly_target(goal_cents, profile["followers"], own_rates(conn, creator_id)),
        },
        "suggestion": suggestion,
        "funnel": {"pitched": pitched_month, "pitches_needed": math_["pitches"], "opened": opened_month,
                   "replied": replied_month,
                   "negotiating": negotiating_n, "negotiating_cents": sum(int(d.get("value_cents") or 0)
                                                                           for d in deals if d.get("stage") == "negotiating"),
                   "booked_or_paid": booked_n},
        "columns": columns,
        "closed": closed,
        "calendar": calendar,
        "your_move_count": len(your_move),
        "recent_views": recent_views[:5],
        "getting_started": getting_started(conn, creator_id),
        "hot": hot,
        "free": None if balance is None else {"pitches_left": left, "limit": balance["limit"],
                                           "locked": sum(1 for c in cards.values() if c.get("locked"))},
    }


def plan_detail(conn, creator_id: int, brand_id: int) -> Optional[Dict[str, Any]]:
    """For a brand on the creator's plan: when it goes out, the ask, and why Polly picked it (facts we hold, never
    guesses). Shown on the card, also to free creators whose plan is paused: it's what Pro would send next."""
    cur = conn.cursor()
    try:
        cur.execute("SAVEPOINT plan_detail")
        cur.execute("SELECT planned_for, offer FROM creator_pitch_plan WHERE creator_id = %s AND brand_id = %s",
                    (creator_id, brand_id))
        row = cur.fetchone()
        if not row:
            cur.execute("RELEASE SAVEPOINT plan_detail")
            return None
        planned_for, offer = row
        cur.execute("RELEASE SAVEPOINT plan_detail")
    except Exception as err:
        print(f"[tracker] plan detail skipped: {err}")
        cur.execute("ROLLBACK TO SAVEPOINT plan_detail")
        return None
    facts = None
    try:
        cur.execute("SAVEPOINT plan_facts")
        cur.execute("""
            SELECT LOWER(COALESCE(b.category, '')), COALESCE(b.min_followers, 0), b.gifting_confirmed_at IS NOT NULL,
                   COALESCE(s.ugc_style, FALSE), s.ads_last_seen
            FROM pr_brands b LEFT JOIN brand_ad_signals s ON s.brand_id = b.id WHERE b.id = %s""", (brand_id,))
        facts = cur.fetchone()
        cur.execute("RELEASE SAVEPOINT plan_facts")
    except Exception as err:
        print(f"[tracker] plan reasons skipped: {err}")
        cur.execute("ROLLBACK TO SAVEPOINT plan_facts")
    reasons: List[str] = []
    if facts:
        category, min_f, gifts, ugc_ads, ads_last = facts
        prof = creator_profile(conn, creator_id)
        followers = int(prof.get("followers") or 0)
        recent_ads = bool(ads_last) and (ads_last if isinstance(ads_last, date) else ads_last.date()) >= (
            _now().date() - timedelta(days=30))
        if ugc_ads and recent_ads:
            reasons.append("🔥 Running creator-style ads right now")
        if gifts:
            reasons.append("🎁 Seen sending product to creators")
        niches = [str(n).replace("_", " ").lower() for n in (prof.get("niches") or [])]
        hit = next((n for n in niches if n and (n in category or category in n)), None)
        if hit:
            reasons.append(f"✨ Fits your {hit} content")
        if followers and int(min_f or 0) and int(min_f) <= followers * 1.25:
            reasons.append(f"✅ In your reach: works with creators from {int(min_f):,} followers")
        elif not int(min_f or 0):
            reasons.append("✅ No follower minimum listed")
    if offer == "paid":
        pays = brand_paid_scores(conn, [brand_id]).get(int(brand_id), 0) >= 2
        reasons.append("💸 Paid ask with your rate: they pay for UGC" if pays else "💸 Paid ask with your rate, for your goal")
    else:
        reasons.append("🎁 Gifted ask: their most likely yes")
    return {"planned_for": planned_for.isoformat() if planned_for else None, "offer": offer or "gifted",
            "reasons": reasons[:4]}


def brand_detail(conn, creator_id: int, brand_id: int) -> Dict[str, Any]:
    """One card's history (existing timeline) plus its deal, and its plan slot if it's planned."""
    out: Dict[str, Any] = {"brand_id": brand_id, "deal": get_deal(conn, creator_id, brand_id),
                           "plan": plan_detail(conn, creator_id, brand_id)}
    try:
        from services.polly_tracker import brand_timeline
        out.update(brand_timeline(conn, creator_id, brand_id) or {})
    except Exception as err:
        print(f"[tracker] brand timeline skipped: {err}")
        conn.rollback()
    if out.get("deal"):
        out["deal"]["next"] = _deal_next(out["deal"], _now())
    return out
