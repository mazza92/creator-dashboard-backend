"""'New brand matches for you' emails (Dec 2026). Two jobs, same look as the approval email, no assistant name:

- new_matches: approved free creators who haven't come back since approval and never pitched. Day 2, then once
  more on day 7. Replaces polly_intro and first_pitch (Polly-branded, timed from signup, not approval).
- new_matches_month: the 1st-5th of the month, every approved free creator still around: fresh matches, and the
  free pitches are back. Replaces month_report (a report card that only went to creators active last month).

Picks come from the same ranking as Matches (services.thanos). Never raises out of a job.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlencode

KIND = "new_matches"
KIND_MONTH = "new_matches_month"
FIRST_AFTER = timedelta(days=2)
SECOND_AFTER = timedelta(days=7)
SECOND_GAP = timedelta(days=5)
WINDOW = timedelta(days=21)            # approved within this, else they're past the activation moment
MONTH_DAYS = (1, 2, 3, 4, 5)       # ~3k recipients, 10 a run every 15 min
MONTH_ACTIVE_WITHIN = timedelta(days=120)  # don't mail long-gone accounts on the 1st (deliverability)
PITCH_EVENTS = ("pitch_single_send", "pitch_handoff", "pitch_batch_send", "directory_pitch_drafted")
FREE_PITCHES = 3


def _pa():
    from services import polly_alerts
    return polly_alerts


def _utm(campaign: str) -> str:
    return urlencode({"utm_source": "email", "utm_medium": "lifecycle", "utm_campaign": campaign})


def _niche_words(niches: Any) -> str:
    vals = [str(n).replace("_", " ").lower() for n in (niches or []) if n][:2]
    return " and ".join(vals)


def pick_brands(conn, creator_id: int, n: int = 3) -> List[Dict[str, Any]]:
    """Top matches for the email, with an email-safe logo or initials."""
    from services.thanos import rank
    from waitlist_emails import _MONO_COLORS, _initials, email_logo

    try:
        cards = list(getattr(rank(conn, creator_id, surface="polly", n=n), "brands", None) or [])[:n]
    except Exception as err:  # noqa: BLE001
        print(f"[new matches] rank failed creator={creator_id}: {err}")
        try:
            conn.rollback()
        except Exception:
            pass
        return []
    out = []
    for i, c in enumerate(cards):
        name = c.get("name") or "Brand"
        out.append({
            "brand_id": int(c["id"]), "brand_name": name, "logo": email_logo(c.get("logo_url")),
            "initials": _initials(name), "color": _MONO_COLORS[i % len(_MONO_COLORS)],
        })
    return out


def email_context(first: str, picks: List[Dict[str, Any]], niche: str, monthly: bool, second: bool = False) -> Dict[str, Any]:
    """Pure template context for matches_email.html."""
    from html import escape

    base = _pa().frontend_url()
    campaign = KIND_MONTH if monthly else KIND
    matches_url = f"{base}/creator/dashboard/matches?{_utm(campaign)}"
    for b in picks:
        b["url"] = matches_url
    name = escape((first or "").strip() or "there")
    for_niche = f" for your {escape(niche)} content" if niche else ""
    if monthly:
        subject = "New brand matches for you this month"
        preheader = "Fresh brands that fit you, and your free pitches are back."
        intro = f"Fresh brands{for_niche} just landed in your matches. Your free pitches are back too."
    elif second and picks:
        lead = picks[0]["brand_name"]
        more = len(picks) - 1
        subject = f"{lead} and {more} more brand{'s' if more != 1 else ''} match you" if more else f"{lead} is a match for you"
        preheader = "Your matches are waiting. One pitch is all it takes to start."
        intro = f"These brands work with creators like you{', ' + escape(niche) + ' creators' if niche else ''}. Your first pitch takes 2 minutes."
    else:
        subject = f"New brand matches for you, {first}" if first else "New brand matches for you"
        preheader = "Brands working with creators like you. Save your favorites and send your first pitch."
        intro = f"Brands working with creators like you{', picked' + for_niche if niche else ''}. Save your favorites and send your first pitch."
    return {
        "subject": subject,
        "preheader": preheader,
        "first_name": name,
        "intro": intro,
        "picks": picks,
        "steps": [
            ("Save", "the brands you love"),
            ("Polish", "your portfolio, it's what brands see first"),
            ("Pitch", "with a ready-made template, add a personal touch"),
        ],
        "action_url": matches_url,
        "action_text": "See my matches →",
        "fine_print": f"{FREE_PITCHES} free pitches every month",
        "autopilot": {
            "title": "Or turn on Autopilot",
            "body": "Your assistant finds brands, pitches them and follows up. You just post. Free for 7 days.",
            "url": f"{base}/creator/dashboard/matches?upgrade=pro&ref={campaign}&{_utm(campaign)}",
            "cta": "Start my free week →",
        },
    }


def render(to_email: str, ctx: Dict[str, Any]) -> str:
    from email_cron_routes import render_email_template

    html, _ = render_email_template(to_email, "matches_email.html", ctx)
    return html


def _send(conn, cid: int, kind: str, ref_id: int, ctx_for: Callable[[Dict[str, Any]], Optional[Dict[str, Any]]],
          dry_run: bool, send_fn: Optional[Callable], test_email: str) -> Optional[Dict[str, Any]]:
    pa = _pa()
    who = pa._recipient(conn, cid, kind=kind)
    if not who or who["is_pro"]:
        return None
    ctx = ctx_for(who)
    if not ctx:
        return None
    unsub = pa._unsubscribe_url(who["user_id"])
    ctx["unsubscribe_url"] = unsub
    item = {"creator_id": cid, "kind": kind, "subject": ctx["subject"], "to": who["email"]}
    if dry_run:
        return item
    html = render(who["email"], ctx)
    result = (send_fn or pa._default_send)(test_email or who["email"], ctx["subject"], html, unsub, kind)
    pa._log_email(conn, cid, kind, (ctx["picks"][0]["brand_id"] if ctx["picks"] else None), ref_id,
                  ctx["subject"], result)
    item["ok"] = bool(result.get("success"))
    return item


def _never_pitched_sql() -> str:
    events = ", ".join(f"'{e}'" for e in PITCH_EVENTS)
    return f"""
        c.last_pitch_at IS NULL
        AND NOT EXISTS (SELECT 1 FROM polly_drafts d WHERE d.creator_id = c.id)
        AND NOT EXISTS (SELECT 1 FROM polly_usage_events e WHERE e.creator_id = c.id AND e.event IN ({events}))
    """


def email_new_matches(conn, limit: int = 15, dry_run: bool = False, send_fn: Optional[Callable] = None,
                      test_email: str = "", now: Optional[datetime] = None) -> List[Dict[str, Any]]:
    """Approved, free, not back since approval, never pitched: day 2, then day 7 (ref_id 1, 2)."""
    pa = _pa()
    now = now or pa.utc_now()
    cur = pa._cursor(conn)
    try:
        cur.execute(f"""
            SELECT c.id AS creator_id, c.creator_niches, c.approved_at,
                   (SELECT MAX(l.ref_id) FROM polly_email_log l
                     WHERE l.creator_id = c.id AND l.kind = %s AND l.ok) AS sent_n,
                   (SELECT MAX(l.sent_at) FROM polly_email_log l
                     WHERE l.creator_id = c.id AND l.kind = %s AND l.ok) AS last_sent
            FROM creators c JOIN users u ON u.id = c.user_id
            WHERE c.approval_status = 'approved'
              AND LOWER(COALESCE(c.subscription_tier, 'free')) <> 'pro' AND COALESCE(c.unlocks_tier, '') <> 'pro'
              AND c.approved_at < %s AND c.approved_at > %s
              AND (u.last_seen_at IS NULL OR u.last_seen_at < c.approved_at + INTERVAL '1 hour')
              AND {_never_pitched_sql()}
            ORDER BY c.approved_at
            LIMIT %s
        """, (KIND, KIND, now - FIRST_AFTER, now - WINDOW, 200))
        rows = [dict(r) for r in cur.fetchall()]
    except Exception as err:  # noqa: BLE001
        conn.rollback()
        print(f"[new matches] query failed: {err}")
        return []
    out: List[Dict[str, Any]] = []
    for row in rows:
        if len(out) >= limit:
            break
        sent_n = int(row.get("sent_n") or 0)
        approved = row["approved_at"] if row["approved_at"].tzinfo else row["approved_at"].replace(tzinfo=timezone.utc)
        last = row.get("last_sent")
        last = (last if last is None or last.tzinfo else last.replace(tzinfo=timezone.utc))
        if sent_n >= 2 or (sent_n == 1 and (approved > now - SECOND_AFTER or (last and last > now - SECOND_GAP))):
            continue  # the second one: day 7 at the earliest, and never sooner than 5 days after the first
        ref = sent_n + 1
        cid = int(row["creator_id"])

        def ctx_for(who, cid=cid, row=row, ref=ref):
            picks = pick_brands(conn, cid)
            if not picks:
                return None
            return email_context(who["first"], picks, _niche_words(row.get("creator_niches")), monthly=False,
                                 second=ref == 2)

        item = _send(conn, cid, KIND, ref, ctx_for, dry_run, send_fn, test_email)
        if item:
            out.append(item)
    return out


def email_monthly_matches(conn, limit: int = 10, dry_run: bool = False, send_fn: Optional[Callable] = None,
                          test_email: str = "", now: Optional[datetime] = None) -> List[Dict[str, Any]]:
    """1st-5th of the month: fresh matches + free pitches are back, once per month (ref_id YYYYMM)."""
    pa = _pa()
    now = now or pa.utc_now()
    if now.day not in MONTH_DAYS:
        return []
    month_ref = int(now.strftime("%Y%m"))
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    cur = pa._cursor(conn)
    try:
        cur.execute("""
            SELECT c.id AS creator_id, c.creator_niches
            FROM creators c JOIN users u ON u.id = c.user_id
            WHERE c.approval_status = 'approved'
              AND LOWER(COALESCE(c.subscription_tier, 'free')) <> 'pro' AND COALESCE(c.unlocks_tier, '') <> 'pro'
              AND c.approved_at < %s
              AND (u.last_seen_at > %s OR c.approved_at > %s)
              AND NOT EXISTS (SELECT 1 FROM polly_email_log l
                              WHERE l.creator_id = c.id AND l.kind = %s AND l.ref_id = %s AND l.ok)
            ORDER BY u.last_seen_at DESC NULLS LAST
            LIMIT %s
        """, (month_start, now - MONTH_ACTIVE_WITHIN, now - MONTH_ACTIVE_WITHIN, KIND_MONTH, month_ref, 200))
        rows = [dict(r) for r in cur.fetchall()]
    except Exception as err:  # noqa: BLE001
        conn.rollback()
        print(f"[new matches] monthly query failed: {err}")
        return []
    out: List[Dict[str, Any]] = []
    for row in rows:
        if len(out) >= limit:
            break
        cid = int(row["creator_id"])

        def ctx_for(who, cid=cid, row=row):
            picks = pick_brands(conn, cid)
            if not picks:
                return None
            return email_context(who["first"], picks, _niche_words(row.get("creator_niches")), monthly=True)

        item = _send(conn, cid, KIND_MONTH, month_ref, ctx_for, dry_run, send_fn, test_email)
        if item:
            out.append(item)
    return out
