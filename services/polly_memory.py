"""Persist Polly threads per creator so leaving Directory doesn't wipe chat."""

from __future__ import annotations
from services.db_ddl import ensure_index


def _json_default(value):
    """Database numbers and dates inside messages / brand cards / notes (Decimal broke the Autopilot fill)."""
    from datetime import date, datetime
    from decimal import Decimal

    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return str(value)


def _Json(obj):
    import json as _j
    from psycopg2.extras import Json as _PgJson

    return _PgJson(obj, dumps=lambda o: _j.dumps(o, default=_json_default))


import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from psycopg2.extras import Json, RealDictCursor

_MAX_MESSAGES = 80

# UTF-8 read as Latin-1: an em dash arrives as "â" plus two control boxes.
_MOJIBAKE_RUN = re.compile(
    r"(?:"
    r"[\u00c2-\u00df][\u0080-\u00bf]"
    r"|[\u00e0-\u00ef][\u0080-\u00bf]{2}"
    r"|[\u00f0-\u00f4][\u0080-\u00bf]{3}"
    r")"
)


def repair_mojibake(text: Optional[str]) -> str:
    """Turn Latin-1-misread UTF-8 punctuation back into the real character."""
    raw = text or ""
    if not raw or not _MOJIBAKE_RUN.search(raw):
        return raw

    def _fix(match: re.Match) -> str:
        chunk = match.group(0)
        try:
            return chunk.encode("latin-1").decode("utf-8")
        except UnicodeError:
            return chunk

    return _MOJIBAKE_RUN.sub(_fix, raw)


_THREAD_TABLE_READY = False


def ensure_polly_thread_table(cursor, conn) -> None:
    global _THREAD_TABLE_READY
    if _THREAD_TABLE_READY:
        return
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS polly_threads (
            creator_id INTEGER PRIMARY KEY,
            messages JSONB NOT NULL DEFAULT '[]'::jsonb,
            suggested_brands JSONB NOT NULL DEFAULT '[]'::jsonb,
            notes JSONB NOT NULL DEFAULT '{}'::jsonb,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    conn.commit()
    _THREAD_TABLE_READY = True


def _same_message(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
    keys = set(a) | set(b)
    keys.discard("id")
    return all(a.get(k) == b.get(k) for k in keys) and bool((a.get("content") or "").strip())


def _clean_message(msg: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(msg, dict):
        return None
    role = (msg.get("role") or "").strip().lower()
    if role not in ("user", "assistant"):
        return None
    content = msg.get("content")
    if content is None:
        content = ""
    out = {
        "id": msg.get("id"),
        "role": role,
        "content": repair_mojibake(str(content))[:8000],
    }
    brands = msg.get("brands")
    if isinstance(brands, list) and brands:
        out["brands"] = brands[:8]
    gigs = msg.get("gigs")
    if isinstance(gigs, list) and gigs:
        out["gigs"] = gigs[:8]
    pitch = msg.get("pitch")
    if isinstance(pitch, dict) and pitch:
        out["pitch"] = pitch
    kit_actions = msg.get("kit_actions")
    if isinstance(kit_actions, list) and kit_actions:
        out["kit_actions"] = kit_actions[:4]
    task_chips = msg.get("task_chips")
    if isinstance(task_chips, list) and task_chips:
        out["task_chips"] = task_chips[:6]
    locked = msg.get("locked_pitch")
    if isinstance(locked, dict) and locked.get("lines"):
        out["locked_pitch"] = locked
    batch = msg.get("pitch_batch")
    if isinstance(batch, dict) and isinstance(batch.get("items"), list) and batch["items"]:
        out["pitch_batch"] = {"items": batch["items"][:3], "status": batch.get("status") or "draft"}
    radar = msg.get("radar")
    if isinstance(radar, dict) and radar.get("status"):
        out["radar"] = {**radar, "brands": (radar.get("brands") or [])[:12]}
    hooks = msg.get("hooks")
    if isinstance(hooks, dict) and hooks.get("scan_id"):
        out["hooks"] = {k: hooks.get(k) for k in ("scan_id", "niche", "band")}
    summary = msg.get("sent_summary")
    if isinstance(summary, dict) and summary.get("sent"):
        out["sent_summary"] = {**summary, "sent": list(summary["sent"])[:10]}
    activity = msg.get("activity")
    if isinstance(activity, dict) and isinstance(activity.get("items"), list) and activity["items"]:
        out["activity"] = {"items": activity["items"][:6], "counts": activity.get("counts") or {},
                           "month": activity.get("month") or {}}
    up = msg.get("upsell")
    if isinstance(up, dict):
        out["upsell"] = {**up, "waiting": (up.get("waiting") or [])[:6]}
    room = msg.get("waiting_room")
    if isinstance(room, dict):
        # Out-of-free-pitches card (services.waiting_room). Was dropped on save until Nov 22 2026, so the chat
        # showed the old upsell card instead.
        out["waiting_room"] = {**room, "drafts": (room.get("drafts") or [])[:5],
                               "checklist": (room.get("checklist") or [])[:6]}
    hot = msg.get("hotlist")
    if isinstance(hot, dict) and isinstance(hot.get("brands"), list) and hot["brands"]:
        out["hotlist"] = {**hot, "brands": hot["brands"][:8]}
    plan = msg.get("goal_plan")
    if isinstance(plan, dict) and isinstance(plan.get("days"), list):
        out["goal_plan"] = {**plan, "days": plan["days"][:7]}
        if msg.get("at"):
            out["at"] = str(msg["at"])[:40]
    kind = msg.get("kind")
    if kind in ("nudge", "brief", "alert", "autopilot", "board", "hooks", "goal_plan", "hotlist", "upsell"):
        out["kind"] = kind
        if msg.get("brief"):
            out["brief"] = msg.get("brief")
        if kind == "board" and isinstance(msg.get("board"), dict):
            out["board"] = msg["board"]
        if kind == "autopilot" and isinstance(msg.get("daily"), str):
            out["daily"] = msg["daily"][:10]  # the day's Autopilot line, rewritten in place
    return out


def sanitize_thread(messages: Optional[List], suggested: Optional[List] = None) -> Dict[str, Any]:
    cleaned = []
    for msg in messages or []:
        item = _clean_message(msg)
        if not item:
            continue
        # Dec 2026: tapping send three times posted "…are written and waiting" three times in a row. A Polly line
        # identical to the one just before it (text and cards) is kept once.
        prev = cleaned[-1] if cleaned else None
        if (prev and item["role"] == "assistant" and prev["role"] == "assistant"
                and _same_message(prev, item)):
            continue
        cleaned.append(item)
    brands = []
    for row in suggested or []:
        if isinstance(row, dict) and row.get("id") and row.get("name"):
            brands.append(row)
    return {
        "messages": cleaned[-_MAX_MESSAGES:],
        "suggested_brands": brands[:12],
    }


def load_thread(conn, creator_id: int) -> Dict[str, Any]:
    cursor = conn.cursor(cursor_factory=RealDictCursor)
    ensure_polly_thread_table(cursor, conn)
    cursor.execute(
        "SELECT messages, suggested_brands, notes FROM polly_threads WHERE creator_id = %s",
        (creator_id,),
    )
    row = cursor.fetchone()
    if not row:
        return {"messages": [], "suggested_brands": [], "notes": {}}
    messages = row.get("messages") or []
    if isinstance(messages, str):
        try:
            messages = json.loads(messages)
        except Exception:
            messages = []
    brands = row.get("suggested_brands") or []
    if isinstance(brands, str):
        try:
            brands = json.loads(brands)
        except Exception:
            brands = []
    notes = row.get("notes") or {}
    if isinstance(notes, str):
        try:
            notes = json.loads(notes)
        except Exception:
            notes = {}
    cleaned = sanitize_thread(messages, brands)
    cleaned["notes"] = notes if isinstance(notes, dict) else {}
    return cleaned


# Dec 15 2026 (Disk IO): a save that changes nothing no longer rewrites the row. The whole chat history is one
# JSON value, so every no-op save used to write it out again (polly_threads was ~3 GB of the database's writes).
def save_thread(
    conn,
    creator_id: int,
    messages: Optional[List] = None,
    suggested: Optional[List] = None,
    notes: Optional[Dict] = None,
) -> Dict[str, Any]:
    cursor = conn.cursor(cursor_factory=RealDictCursor)
    ensure_polly_thread_table(cursor, conn)
    payload = sanitize_thread(messages, suggested)
    if notes is None:
        cursor.execute(
            """
            INSERT INTO polly_threads (creator_id, messages, suggested_brands, updated_at)
            VALUES (%s, %s, %s, NOW())
            ON CONFLICT (creator_id) DO UPDATE SET
                messages = EXCLUDED.messages,
                suggested_brands = EXCLUDED.suggested_brands,
                updated_at = NOW()
            WHERE polly_threads.messages IS DISTINCT FROM EXCLUDED.messages
               OR polly_threads.suggested_brands IS DISTINCT FROM EXCLUDED.suggested_brands
            """,
            (creator_id, _Json(payload["messages"]), _Json(payload["suggested_brands"])),
        )
    else:
        cursor.execute(
            """
            INSERT INTO polly_threads (creator_id, messages, suggested_brands, notes, updated_at)
            VALUES (%s, %s, %s, %s, NOW())
            ON CONFLICT (creator_id) DO UPDATE SET
                messages = EXCLUDED.messages,
                suggested_brands = EXCLUDED.suggested_brands,
                notes = EXCLUDED.notes,
                updated_at = NOW()
            WHERE polly_threads.messages IS DISTINCT FROM EXCLUDED.messages
               OR polly_threads.suggested_brands IS DISTINCT FROM EXCLUDED.suggested_brands
               OR polly_threads.notes IS DISTINCT FROM EXCLUDED.notes
            """,
            (
                creator_id,
                _Json(payload["messages"]),
                _Json(payload["suggested_brands"]),
                _Json(notes if isinstance(notes, dict) else {}),
            ),
        )
    conn.commit()
    payload["notes"] = notes if isinstance(notes, dict) else {}
    return payload


NOTE_REPEAT_LOOKBACK = 12
_NOTE_LOG_READY = False


def _norm_note(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip().lower()


def repeats_recent_note(messages: Optional[List], content: str, lookback: int = NOTE_REPEAT_LOOKBACK) -> bool:
    """Polly already said exactly this in the last few messages."""
    want = _norm_note(content)
    if not want:
        return False
    recent = [m for m in (messages or [])[-lookback:] if isinstance(m, dict) and m.get("role") == "assistant"]
    return any(_norm_note(m.get("content")) == want for m in recent)


def _note_log_cursor(conn):
    global _NOTE_LOG_READY
    cur = conn.cursor()
    if not _NOTE_LOG_READY:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS polly_note_log (
                id SERIAL PRIMARY KEY,
                creator_id INTEGER NOT NULL,
                note_key TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        ensure_index(cur, "CREATE INDEX IF NOT EXISTS idx_polly_note_log_key "
            "ON polly_note_log (creator_id, note_key, created_at DESC)")
        conn.commit()
        _NOTE_LOG_READY = True
    return cur


def note_sent_within(conn, creator_id: int, key: str, within: timedelta) -> bool:
    cur = _note_log_cursor(conn)
    cur.execute(
        "SELECT 1 FROM polly_note_log WHERE creator_id = %s AND note_key = %s AND created_at > %s LIMIT 1",
        (creator_id, key, datetime.now(timezone.utc) - within),
    )
    return cur.fetchone() is not None


def record_note_sent(conn, creator_id: int, key: str) -> None:
    cur = _note_log_cursor(conn)
    cur.execute("INSERT INTO polly_note_log (creator_id, note_key) VALUES (%s, %s)", (creator_id, key))
    conn.commit()


def save_notes(conn, creator_id: int, notes: Dict[str, Any]) -> None:
    """Notes only: the client owns the message list and saves it separately."""
    cursor = conn.cursor()
    ensure_polly_thread_table(cursor, conn)
    cursor.execute(
        "UPDATE polly_threads SET notes = %s, updated_at = NOW() WHERE creator_id = %s",
        (_Json(notes if isinstance(notes, dict) else {}), creator_id),
    )
    conn.commit()
