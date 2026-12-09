"""Pitch drawer (Matches / Directory): keep the pitch Polly wrote so reopening a brand costs no AI call, and cap
rewrites (a new tone / opening, or "Rewrite") per brand per day.

Dec 2026: every reopen of the drawer and every "Make it yours" tap called the pitch writer again, without limit,
for free and Pro creators alike. Credits were never the leak (writing a pitch already holds one, a free creator
holds at most their free pitches); repeat writes for the same brand were.

Everything lives in Polly's notes (the same JSON thread the drawer already reads and writes), so no new table:
    notes["drawer_pitches"][brand_id] = {"pitch": {...}, "style": {...}, "at": iso}
    notes["drawer_rewrites"][brand_id] = {"day": "YYYY-MM-DD", "n": int}
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

KEEP_DAYS = 7          # a saved pitch older than this is written fresh
KEEP_BRANDS = 12       # newest brands kept in notes
REWRITES_PER_DAY = 5   # per brand, per creator

REWRITE_LIMIT_MESSAGE = (
    "You've rewritten this pitch a few times today. Edit it directly, or come back tomorrow for a new version."
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def cached(notes: Optional[Dict[str, Any]], brand_id: Any, now: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
    """The saved pitch for this brand, if it is recent and not sent yet."""
    notes = notes or {}
    bid = str(brand_id or "")
    entry = (notes.get("drawer_pitches") or {}).get(bid)
    if not isinstance(entry, dict) or not isinstance(entry.get("pitch"), dict):
        return None
    sent = (notes.get("pitch_outbox") or {}).get(bid)
    if isinstance(sent, dict) and sent.get("sent_at"):
        return None
    try:
        at = datetime.fromisoformat(str(entry.get("at")))
    except ValueError:
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    if (now or _now()) - at > timedelta(days=KEEP_DAYS):
        return None
    return entry


def remember(notes: Dict[str, Any], brand_id: Any, pitch: Dict[str, Any], style: Any,
             now: Optional[datetime] = None) -> Dict[str, Any]:
    bid = str(brand_id or "")
    if not bid or not isinstance(pitch, dict):
        return notes
    store = dict(notes.get("drawer_pitches") or {})
    store.pop(bid, None)
    store[bid] = {"pitch": pitch, "style": style, "at": (now or _now()).isoformat()}
    notes["drawer_pitches"] = dict(list(store.items())[-KEEP_BRANDS:])
    return notes


def rewrites_today(notes: Optional[Dict[str, Any]], brand_id: Any, now: Optional[datetime] = None) -> int:
    entry = ((notes or {}).get("drawer_rewrites") or {}).get(str(brand_id or ""))
    if not isinstance(entry, dict) or entry.get("day") != (now or _now()).date().isoformat():
        return 0
    try:
        return int(entry.get("n") or 0)
    except (TypeError, ValueError):
        return 0


def count_rewrite(notes: Dict[str, Any], brand_id: Any, now: Optional[datetime] = None) -> Dict[str, Any]:
    bid = str(brand_id or "")
    day = (now or _now()).date().isoformat()
    store = dict(notes.get("drawer_rewrites") or {})
    n = rewrites_today(notes, bid, now) + 1
    store.pop(bid, None)
    store[bid] = {"day": day, "n": n}
    notes["drawer_rewrites"] = dict(list(store.items())[-KEEP_BRANDS:])
    return notes


def is_rewrite(body: Dict[str, Any]) -> bool:
    """A new tone / opening or an explicit "Rewrite": the creator asked for a different version."""
    return bool(body.get("rewrite")) or any(isinstance(body.get(k), str) and body.get(k) for k in ("tone", "angle"))
