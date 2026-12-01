"""Polly's home as a brand deal agent (Dec 2026): one payload for the screen at the top of Polly.

One product, two experiences:
- before activation (free / not on Pro): what Polly COULD do: brands lined up with evidence, the real sending plan
  from the Autopilot settings, one button to activate;
- after activation (Pro): what Polly IS doing: live status (last action, next scheduled action), what needs the
  creator, positive brand signals first, routine work collapsed, the next brands with evidence, and the path to a
  first paid collaboration (Discover -> Pitch -> Reply -> Negotiation -> Won) with the next best action.

Every line is backed by data. Brand evidence states its window and only shows from MIN_EVIDENCE events:
- replies: creators with a positive reply from the brand in the last 30 days (same audience band when possible)
- gifting: gifting confirmed (services.gifting_confirmed) in the last 60 days
- kit opens: other creators' kits the brand opened in the last 30 days
Inbox kind comes from services.atlas.contacts ("creator team inbox · verified").
Newcollab can't read inboxes (gmail.send only): a kit open is never presented as a reply; the creator confirms.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

MIN_EVIDENCE = 2
REPLY_WINDOW = timedelta(days=30)
GIFT_WINDOW = timedelta(days=60)
KIT_WINDOW = timedelta(days=30)
POSITIVE = ("brand_replied_interested", "brand_replied_question")
STAGES = (("discover", "Discover"), ("pitch", "Pitch"), ("reply", "Reply"), ("negotiation", "Negotiation"),
          ("won", "Won"))
NEXT_ACTION = {
    "discover": "Approve your first pitches and I'll start sending.",
    "pitch": "Kit opens come first. When a brand opens yours, check your inbox and tell me if they wrote.",
    "reply": "Answer within a day: tell me what they said and I'll draft your reply.",
    "negotiation": "Agree what you'll make and your rate. I can draft the rate reply.",
    "won": "Deliver, then log it in the Tracker so I can find you more like it.",
}
INBOX_LABEL = {"creator": "Creator team inbox", "marketing": "Marketing inbox", "pr": "PR inbox",
               "person": "Named contact", "generic": "General inbox", "support": "Customer care inbox"}
RATE_PER_VIDEO = 100     # dollars: the UGC rate the welcome flow's goal step uses (WelcomeFlow.outreachPlan)
WEEKS_PER_MONTH = 4.3
MAX_LINED_UP = 40


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(ts):
    if ts is None:
        return None
    if isinstance(ts, str):
        try:
            ts = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except ValueError:
            return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def _rows(conn, sql: str, params) -> List[Dict[str, Any]]:
    from psycopg2.extras import RealDictCursor
    try:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(sql, params)
        return [dict(r) for r in cur.fetchall()]
    except Exception as err:  # noqa: BLE001
        print(f"[Polly agent] query skipped: {err}")
        try:
            conn.rollback()
        except Exception:
            pass
        return []


def _when(ts, now: datetime) -> str:
    ts = _aware(ts)
    if not ts:
        return ""
    if ts.date() == now.date():
        return f"Today {ts.strftime('%H:%M')}"
    if ts.date() == (now + timedelta(days=1)).date():
        return "Tomorrow"
    return ts.strftime("%a")


def _ago(ts, now: datetime) -> str:
    ts = _aware(ts)
    if not ts:
        return ""
    mins = int((now - ts).total_seconds() // 60)
    if mins < 1:
        return "just now"
    if mins < 60:
        return f"{mins} min ago"
    if mins < 1440:
        return f"{mins // 60} h ago"
    return f"{mins // 1440} d ago"


def initials(name: str) -> str:
    words = [w for w in "".join(c if c.isalnum() else " " for c in (name or "")).split() if w]
    if not words:
        return "?"
    return (words[0][0] + (words[1][0] if len(words) > 1 else (words[0][1] if len(words[0]) > 1 else ""))).upper()


def niches_of(creator: Optional[Dict[str, Any]]) -> List[str]:
    raw = (creator or {}).get("creator_niches") or (creator or {}).get("niche") or []
    if isinstance(raw, str):
        import json
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = [raw]
    return [str(n).strip().lower() for n in (raw or []) if str(n).strip()][:3]


# --- Brand evidence --------------------------------------------------------------------------------------------

def evidence(conn, brand_ids: List[int], band: Optional[str], now: Optional[datetime] = None) -> Dict[int, Dict]:
    """brand_id -> {'why': str|None, 'who': str} from real data with stated windows."""
    from services.atlas.contacts import classify
    from services.thanos.model import size_band

    now = now or _now()
    ids = [int(i) for i in brand_ids if i]
    if not ids:
        return {}
    out: Dict[int, Dict[str, Any]] = {i: {"why": None, "who": ""} for i in ids}
    replies = _rows(conn, """
        SELECT e.brand_id, COUNT(DISTINCT e.creator_id) AS n,
               ARRAY_AGG(DISTINCT COALESCE(c.followers_count, c.social_follower_count, 0)) AS followers
        FROM polly_timeline_events e JOIN creators c ON c.id = e.creator_id
        WHERE e.brand_id = ANY(%s) AND e.event_type = ANY(%s) AND e.occurred_at > %s
        GROUP BY e.brand_id""", (ids, list(POSITIVE), now - REPLY_WINDOW))
    gifts = _rows(conn, """
        SELECT id AS brand_id, gifting_confirmed_at, LOWER(COALESCE(category, '')) AS category
        FROM pr_brands WHERE id = ANY(%s) AND gifting_confirmed_at > %s""", (ids, now - GIFT_WINDOW))
    kits = _rows(conn, """
        SELECT brand_id, COUNT(DISTINCT creator_id) AS n FROM polly_timeline_events
        WHERE brand_id = ANY(%s) AND event_type = 'portfolio_viewed' AND occurred_at > %s
        GROUP BY brand_id""", (ids, now - KIT_WINDOW))
    inbox = _rows(conn, """SELECT id AS brand_id, contact_email, LOWER(COALESCE(email_status, '')) AS status
                           FROM pr_brands WHERE id = ANY(%s)""", (ids,))
    for r in replies:
        similar = sum(1 for f in (r.get("followers") or []) if band and size_band(f) == band)
        n = int(r.get("n") or 0)
        if similar >= MIN_EVIDENCE:
            out[r["brand_id"]]["why"] = f"Replied to {similar} creators with a similar audience in the last 30 days"
        elif n >= MIN_EVIDENCE:
            out[r["brand_id"]]["why"] = f"Replied to {n} creators on Newcollab in the last 30 days"
    for r in gifts:
        if not out[r["brand_id"]]["why"]:
            cat = r.get("category") or ""
            out[r["brand_id"]]["why"] = (f"Confirmed gifting to {cat + ' ' if cat and cat != 'other' else ''}"
                                         "creators in the last 60 days")
    for r in kits:
        if not out[r["brand_id"]]["why"] and int(r.get("n") or 0) >= MIN_EVIDENCE:
            out[r["brand_id"]]["why"] = f"Opened the kits of {int(r['n'])} creators in the last 30 days"
    for r in inbox:
        kind = classify(r.get("contact_email"))[0]
        label = INBOX_LABEL.get(kind)
        if label:
            out[r["brand_id"]]["who"] = label + (" · verified" if r.get("status") in ("valid", "catch-all") else "")
    return out


def _brand_rows(cards: List[Dict[str, Any]], ev: Dict[int, Dict], now: datetime) -> List[Dict[str, Any]]:
    rows = []
    for c in cards:
        bid = int(c.get("id") or c.get("brand_id") or 0)
        e = ev.get(bid) or {}
        name = c.get("name") or c.get("brand_name") or "Brand"
        rows.append({
            "brand_id": bid, "name": name, "initials": initials(name), "logo": c.get("logo_url") or c.get("logo"),
            "why": e.get("why") or c.get("fallback_why") or "Fits your niche, and their inbox checks out",
            "evidence": bool(e.get("why")), "who": e.get("who") or "", "when": _when(c.get("when"), now),
        })
    return rows


# --- Goal plan and proof ---------------------------------------------------------------------------------------

def goal_plan(conn, creator_id: int) -> Optional[Dict[str, Any]]:
    """The creator's monthly goal as an outreach plan, the same math as the welcome flow's goal step
    (WelcomeFlow.outreachPlan): deals at the UGC rate, pitches from their reply x deal rates, per week and per day.
    Plus what Autopilot actually sends for that goal once activated (services.creator_tracker.sync_autopilot_target:
    the goal sets the standard volume; the 20-a-day plan is picked by hand)."""
    import math
    from services.creator_tracker import get_goal, own_rates
    from services.polly_autopilot import STANDARD_TARGET_MAX, WEEKDAYS, clamp_target, effective_target, sends_per_day
    try:
        goal = get_goal(conn, creator_id)
        rates = own_rates(conn, creator_id)
    except Exception as err:  # noqa: BLE001
        print(f"[Polly agent] goal skipped: {err}")
        conn.rollback()
        return None
    if not goal or not goal.get("amount_cents"):
        return None
    cents = int(goal["amount_cents"])
    deals = max(1, math.ceil((cents / 100) / RATE_PER_VIDEO))
    pitches = math.ceil(deals / max(0.001, float(rates["reply_rate"]) * float(rates["deal_rate"])))
    per_week = max(1, round(pitches / WEEKS_PER_MONTH))
    target = min(STANDARD_TARGET_MAX, clamp_target(pitches))
    manual = _rows(conn, """SELECT monthly_target FROM polly_autopilot
                            WHERE creator_id = %s AND target_source = 'manual'""", (creator_id,))
    if manual and manual[0].get("monthly_target"):
        target = effective_target(manual[0]["monthly_target"])  # a volume they picked by hand wins
    cap = sends_per_day(target, list(WEEKDAYS))
    return {"amount_cents": cents, "label": f"${cents // 100:,}", "per_week": per_week,
            "per_day": max(1, math.ceil(per_week / 5)), "cap_per_day": cap, "covered_per_week": cap * 5}


_RATE_CACHE: Dict[str, Any] = {}


def _kit_open_rate(conn, now: Optional[datetime] = None) -> tuple:
    """(pitches sent in 60 days, how many of those brands opened the creator's kit). Platform-wide: cached 1 hour."""
    now = now or _now()
    hit = _RATE_CACHE.get("v")
    if hit and hit[0] > now - timedelta(hours=1):
        return hit[1]
    rows = _rows(conn, """
        SELECT COUNT(*) AS sent, COUNT(o.creator_id) AS opened
        FROM polly_autopilot_queue q
        LEFT JOIN (SELECT DISTINCT creator_id, brand_id FROM polly_timeline_events
                   WHERE event_type = 'portfolio_viewed' AND occurred_at > NOW() - INTERVAL '90 days') o
          ON o.creator_id = q.creator_id AND o.brand_id = q.brand_id
        WHERE q.sent_at > NOW() - INTERVAL '60 days' AND q.brand_id IS NOT NULL""", ())
    r = rows[0] if rows else {}
    val = (int(r.get("sent") or 0), int(r.get("opened") or 0))
    _RATE_CACHE["v"] = (now, val)
    return val


def proof(conn, brand_ids: List[int], ev: Dict[int, Dict]) -> List[str]:
    """Why these brands, from real counts only: direct team contacts, recent creator activity, and how often
    brands open the kit Polly pitches with (live, last 60 days)."""
    n = len([i for i in brand_ids if i])
    out: List[str] = []
    if n:
        direct = sum(1 for i in brand_ids if any(k in ((ev.get(i) or {}).get("who") or "")
                                                 for k in ("Creator team", "Marketing", "PR inbox")))
        verified = sum(1 for i in brand_ids if "verified" in ((ev.get(i) or {}).get("who") or ""))
        if direct:
            out.append(f"{direct} of your {n} brands: a direct line to their creator, marketing or PR team"
                       + (f" ({verified} verified)" if verified else ""))
        active = sum(1 for i in brand_ids if (ev.get(i) or {}).get("why"))
        if active >= MIN_EVIDENCE:
            out.append(f"{active} of them replied to, gifted or looked at creators like you recently")
    sent, opened = _kit_open_rate(conn)
    if sent >= 500 and opened:
        out.append(f"1 in {max(2, round(sent / opened))} brands Polly pitched in the last 60 days opened the creator's kit")
    return out


# --- Sections --------------------------------------------------------------------------------------------------

def _stages(conn, creator_id: int, tracker: Dict[str, Any]) -> Dict[str, Any]:
    q = _rows(conn, """
        SELECT
          (SELECT COUNT(*) FROM polly_autopilot_queue WHERE creator_id = %(c)s AND status IN ('draft', 'approved')
             AND sent_at IS NULL) AS discover,
          (SELECT COUNT(DISTINCT brand_id) FROM polly_timeline_events WHERE creator_id = %(c)s
             AND event_type = 'pitch_sent') AS pitch,
          (SELECT COUNT(DISTINCT brand_id) FROM polly_timeline_events WHERE creator_id = %(c)s
             AND event_type = ANY(%(pos)s)) AS reply""", {"c": creator_id, "pos": list(POSITIVE)})
    row = q[0] if q else {}
    f = tracker.get("funnel") or {}
    counts = {"discover": int(row.get("discover") or 0), "pitch": int(row.get("pitch") or 0),
              "reply": int(row.get("reply") or 0), "negotiation": int(f.get("negotiating") or 0),
              "won": int(f.get("booked_or_paid") or 0)}
    current = "discover"
    for key, _label in STAGES:
        if counts[key] > 0:
            current = key
    return {"goal": "Your goal: first paid brand collaboration",
            "stages": [{"key": k, "label": label, "count": counts[k], "current": k == current} for k, label in STAGES],
            "current": current, "next_action": NEXT_ACTION[current]}


def _needs(tracker: Dict[str, Any], activity: Dict[str, Any], drafts: int, now: datetime,
           early: Dict[str, datetime]) -> List[Dict[str, Any]]:
    """At most 3, most important first: replies to answer, pitches waiting, kit opens to check."""
    needs: List[Dict[str, Any]] = []
    for col in tracker.get("columns") or []:
        for card in col.get("cards") or []:
            nxt = card.get("next") or {}
            if nxt.get("your_move") and nxt.get("action") in ("replied", "answer", "address", "date"):
                name = card.get("brand_name") or "A brand"
                needs.append({"kind": "reply", "title": f"{name}: {nxt.get('label')}",
                              "text": "They wrote back. Tell me what they said and I'll draft your answer.",
                              "actions": [{"label": "Help me answer", "chip": {
                                  "id": "checkin_replied", "label": f"I heard back from {name}", "action": "task_act",
                                  "brand_id": card.get("brand_id"), "brand_name": name}}]})
    if drafts:
        needs.append({"kind": "drafts", "title": f"{drafts} pitch{'es' if drafts > 1 else ''} waiting for you",
                      "text": "Check them and they go out on schedule.",
                      "actions": [{"label": "Review pitches", "href": "/creator/dashboard/tracker"}]})
    for item in activity.get("items") or []:
        if item.get("type") != "kit_view" or not item.get("brand_id"):
            continue
        name = item.get("brand_name") or "A brand"
        twice = " twice" if "times" in (item.get("text") or "") else ""
        opens = early.get(str(item["brand_id"])) or early.get(name.strip().lower())
        actions = [{"label": "They contacted me", "chip": {
            "id": "checkin_replied", "label": f"I heard back from {name}", "action": "task_act",
            "brand_id": item["brand_id"], "brand_name": name}}]
        if opens:
            actions.append({"label": f"Follow-up opens {opens.strftime('%a')}", "disabled": True})
        else:
            actions.append({"label": "Help me follow up", "chip": {
                "id": "draft_followup", "label": f"Draft a follow-up to {name}", "action": "generate_pitch",
                "brand_id": item["brand_id"], "brand_name": name, "is_followup": True}})
        needs.append({"kind": "kit_view", "title": f"{name} opened your kit{twice}",
                      "text": "A strong sign they're deciding. Opening isn't replying: check your inbox.",
                      "actions": actions})
    return needs[:3]


def _today(activity: Dict[str, Any], now: datetime) -> Dict[str, Any]:
    """Positive brand signals first; routine work (sends, follow-ups) collapsed into one summary."""
    items = activity.get("items") or []
    highlights = [{"type": i["type"], "brand": i.get("brand_name"), "text": i.get("text"),
                   "meta": _ago(i.get("at"), now)} for i in items if i.get("type") in ("reply", "kit_view")]
    routine = [{"type": i["type"], "brand": i.get("brand_name"), "text": i.get("text"),
                "meta": _ago(i.get("at"), now) if i.get("type") != "next" else ""}
               for i in items if i.get("type") in ("sent", "followup_sent", "next")]
    c = activity.get("counts") or {}
    bits = []
    if c.get("sent"):
        bits.append(f"{c['sent']} pitch{'es' if c['sent'] > 1 else ''}")
    if c.get("followups"):
        bits.append(f"{c['followups']} follow-up{'s' if c['followups'] > 1 else ''}")
    summary = f"I sent {' and '.join(bits)} from your Gmail" if bits else ""
    return {"highlights": highlights[:3], "routine": routine[:5], "routine_summary": summary}



def _plan_per_day() -> Dict[str, int]:
    from services.polly_autopilot import (DEFAULT_FOLLOWUPS, WARMUP_PER_DAY, effective_target,
                                          parse_send_days, sends_per_day)
    return {"per_day": sends_per_day(effective_target(None), parse_send_days(None)), "warmup": WARMUP_PER_DAY,
            "followups": DEFAULT_FOLLOWUPS}


# --- Entry point -----------------------------------------------------------------------------------------------

def agent_home(conn, creator_id: int, creator: Optional[Dict[str, Any]] = None, *, is_pro: bool = False,
               now: Optional[datetime] = None) -> Dict[str, Any]:
    from services.thanos.model import size_band

    now = now or _now()
    niches = niches_of(creator)
    fol = _rows(conn, "SELECT COALESCE(followers_count, social_follower_count, 0) AS f FROM creators WHERE id = %s",
                (creator_id,))
    band = size_band((fol[0] if fol else {}).get("f"))
    base = {"niches": ", ".join(niches)}
    if not is_pro:
        return {**base, **_before(conn, creator_id, niches, band, now)}
    return {**base, **_after(conn, creator_id, band, now)}


def _before(conn, creator_id: int, niches: List[str], band: Optional[str], now: datetime) -> Dict[str, Any]:
    from services.thanos import rank

    plan = goal_plan(conn, creator_id)
    want = min(MAX_LINED_UP, max(14, plan["per_week"] if plan else 14))
    try:
        ranking = rank(conn, creator_id, surface="polly", n=want)
        cards = list(ranking.brands)
    except Exception as err:  # noqa: BLE001
        print(f"[Polly agent] ranking skipped: {err}")
        conn.rollback()
        cards = []
    default = _plan_per_day()
    ev = evidence(conn, [c.get("id") for c in cards], band, now)
    ordered = sorted(cards, key=lambda c: 0 if (ev.get(int(c.get("id") or 0)) or {}).get("why") else 1)
    niche = (niches[0] if niches else "your")
    n = len(cards)
    cap = plan["cap_per_day"] if plan else default["per_day"]
    note = ""
    if plan:
        sub = (f"Your {plan['label']} goal needs about {plan['per_week']} pitches a week. Once activated, I send up to "
               f"{cap} a day from your Gmail, follow up for you and tell you when brands show interest.")
        if plan["covered_per_week"] < plan["per_week"]:
            note = (f"{cap} a day covers {plan['covered_per_week']} a week. Switch to 20 a day in Autopilot settings "
                    "for your full goal.")
        funnel = [{"value": n, "label": "lined up", "hot": True},
                  {"value": plan["per_week"], "label": "a week for your goal"},
                  {"value": cap, "label": "a day"}, {"value": 0, "label": "for you to do"}]
    else:
        sub = (f"Once activated, I send up to {cap} pitches a day from your Gmail, follow up for you and tell you "
               "when brands show interest.")
        funnel = [{"value": n, "label": "lined up", "hot": True}, {"value": cap, "label": "a day"},
                  {"value": default["followups"], "label": "follow-ups"}, {"value": 0, "label": "for you to do"}]
    return {
        "state": "ready",
        "headline": "Let Polly find your next brand deal",
        "matched": (f"{n} brands lined up for your first week, matched to your {niche} niche and your audience "
                    "size.") if n else "",
        "sub": sub,
        "note": note,
        "funnel": funnel,
        "goal_plan": plan,
        "proof": proof(conn, [int(c.get("id") or 0) for c in cards], ev),
        "cta": {"label": "Activate my agent · $19/month",
                "chip": {"id": "unlock_pro", "label": "Activate my agent", "action": "unlock_pro"}},
        "free_alt": {"label": "or send 3 pitches yourself, free",
                     "chip": {"id": "first_matches", "label": "Show me my best brands", "action": "suggest_brands"}},
        "next_title": "Who I'd pitch first",
        "next": _brand_rows(ordered[:3], ev, now),
        "next_more": max(n - 3, 0),
    }


def _after(conn, creator_id: int, band: Optional[str], now: datetime) -> Dict[str, Any]:
    from services.creator_tracker import build_tracker
    from services.polly_activity import collect
    from services.polly_tracker import early_followup_brands
    from services.polly_autopilot import settings

    try:
        tracker = build_tracker(conn, creator_id, now=now)
    except Exception as err:  # noqa: BLE001
        print(f"[Polly agent] tracker skipped: {err}")
        conn.rollback()
        tracker = {}
    week = collect(conn, creator_id, since=now - timedelta(days=7), now=now, include_todo=False)
    day = collect(conn, creator_id, since=now - timedelta(hours=24), now=now, include_todo=False)
    try:
        early = early_followup_brands(conn, creator_id)
    except Exception:  # noqa: BLE001
        conn.rollback()
        early = {}
    try:
        enabled = bool(settings(conn, creator_id).get("enabled"))
    except Exception:  # noqa: BLE001
        conn.rollback()
        enabled = True
    queue = _rows(conn, """
        SELECT brand_id, brand_name, status, scheduled_for FROM polly_autopilot_queue
        WHERE creator_id = %s AND sent_at IS NULL AND status IN ('draft', 'approved')
        ORDER BY scheduled_for NULLS LAST, id""", (creator_id,))
    drafts = sum(1 for q in queue if q.get("status") == "draft")
    last = _rows(conn, """
        SELECT brand_name, GREATEST(sent_at, COALESCE(followup_sent_at, sent_at)) AS at,
               (followup_sent_at IS NOT NULL AND followup_sent_at >= sent_at) AS followup
        FROM polly_autopilot_queue WHERE creator_id = %s AND sent_at IS NOT NULL
        ORDER BY 2 DESC LIMIT 1""", (creator_id,))
    upcoming = [q for q in queue if _aware(q.get("scheduled_for")) and _aware(q["scheduled_for"]) > now]

    views = [i for i in week.get("items") or [] if i.get("type") == "kit_view"]
    replies = [i for i in week.get("items") or [] if i.get("type") == "reply"]
    c = week.get("counts") or {}
    if replies:
        headline = f"You heard back from {replies[0].get('brand_name') or 'a brand'} this week."
    elif views:
        twice = next((v for v in views if "times" in (v.get("text") or "")), None)
        headline = (f"{len(views)} brand{'s' if len(views) > 1 else ''} opened your kit this week."
                    + (f" {twice.get('brand_name')} looked more than once." if twice else ""))
    elif c.get("sent"):
        headline = f"I pitched {c['sent']} brands for you this week."
    else:
        headline = "I'm lining up your next brands."

    live = {}
    if last:
        verb = "Followed up with" if last[0].get("followup") else "Pitched"
        live["last"] = f"{verb} {last[0].get('brand_name')} · {_ago(last[0].get('at'), now)}"
    if upcoming:
        live["next"] = f"Next pitch: {upcoming[0].get('brand_name')} · {_when(upcoming[0]['scheduled_for'], now)}"
    stages = _stages(conn, creator_id, tracker)
    plan = goal_plan(conn, creator_id)
    if plan:
        stages["goal"] = f"Your goal: {plan['label']} a month, starting with a first paid collab"
    live["progressing"] = stages["stages"][2]["count"] + stages["stages"][3]["count"]

    next_cards = [{"id": q["brand_id"], "brand_name": q.get("brand_name"), "when": q.get("scheduled_for")}
                  for q in queue if q.get("brand_id")][:3]
    ev = evidence(conn, [q["id"] for q in next_cards], band, now)
    return {
        "state": "working" if enabled else "paused",
        "headline": headline,
        "live": live,
        "work": [w for w in (f"{len(queue)} brands lined up" if queue else None,
                             f"{drafts} pitch{'es' if drafts > 1 else ''} waiting for you" if drafts else None) if w],
        "funnel": [{"value": int(c.get("sent") or 0), "label": "sent this week"},
                   {"value": int(c.get("kit_views") or 0), "label": "opened kit", "hot": bool(c.get("kit_views"))},
                   {"value": int(c.get("replies") or 0), "label": "replied"},
                   {"value": live["progressing"], "label": "progressing"}],
        "goal": stages,
        "needs": _needs(tracker, week, drafts, now, early),
        "today": _today(day, now),
        "next_title": "Up next",
        "next": _brand_rows(next_cards, ev, now),
        "proof": proof(conn, [q["id"] for q in next_cards], ev),
        "next_more": max(len(queue) - 3, 0),
    }
