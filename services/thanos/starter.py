"""Thanos starter mode: a new Pro creator's first pitches go where replies are most likely.

Why (Dec 2026, Pro creators since September): a brand reply in the first 14 days is what keeps a subscriber
(56% still paying after 30 days with one, 21% without), and only 1 in 5 got one. Their first-week sends reached
reply-proven brands 11-16% of the time: Thompson exploration and a random 300-brand sample per level decide most of
a new creator's list, which is right for learning across the platform and wrong for someone deciding in week one
whether Newcollab works.

Who is a starter: on Pro (trials included), in their first STARTER_DAYS days, no brand reply yet, and fewer than
STARTER_SENDS pitches sent since they started. Their first reply or their 40th pitch ends it, whichever comes
first, so a creator who hears back on day 3 stops being protected and one with nothing after a week keeps it.

What changes (services.thanos.engine.rank, pitching surfaces only): niches stay strict; no exploration; brands
that answered creators are fetched first (not left to the random sample); proven brands, in-reach brands and
PR / named inboxes weigh more (services.thanos.model.multipliers starter=True); and fatigue bites sooner, so new
creators are spread across proven brands instead of all landing in the same inboxes.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

STARTER_DAYS = 21
STARTER_SENDS = 40
STARTER_SURFACES = ("autopilot", "plan", "polly", "first_matches", "matches")


def _aware(value):
    if value is not None and getattr(value, "tzinfo", None) is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def starter_phase(conn, creator_id: Optional[int], now: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
    """{'day': n, 'sends': n} while the creator is a starter, else None. Never raises (None on any error)."""
    if not creator_id or conn is None:
        return None
    now = now or datetime.now(timezone.utc)
    try:
        cur = conn.cursor()
        cur.execute("""
            SELECT COALESCE(c.subscription_tier, 'free'), c.subscription_started_at,
                   (SELECT COUNT(*) FROM polly_autopilot_queue q
                     WHERE q.creator_id = c.id AND q.sent_at IS NOT NULL
                       AND q.sent_at >= COALESCE(c.subscription_started_at, NOW())),
                   EXISTS (SELECT 1 FROM polly_timeline_events e
                            WHERE e.creator_id = c.id AND e.event_type LIKE 'brand_replied%%')
            FROM creators c WHERE c.id = %s
        """, (int(creator_id),))
        row = cur.fetchone()
    except Exception as err:  # noqa: BLE001
        print(f"[Thanos] starter check skipped creator={creator_id}: {err}")
        try:
            conn.rollback()
        except Exception:
            pass
        return None
    if not row:
        return None
    vals = list(row.values()) if isinstance(row, dict) else list(row)
    tier, started, sends, replied = vals[0], _aware(vals[1]), int(vals[2] or 0), bool(vals[3])
    if str(tier) != "pro" or not started or replied or sends >= STARTER_SENDS:
        return None
    if not (started <= now < started + timedelta(days=STARTER_DAYS)):
        return None
    return {"day": (now - started).days + 1, "sends": sends}
