"""Onboarding revamp (Dec 2026): show the creator their assistant already working before they finish signing up.

- preview():      what we read from their profile, played back for "Here's what we learned about you"
                  (name, avatar, followers, niches detected from their videos, a bio drafted from their profile).
- first_brands(): the first brands their assistant would pitch (Thanos, same ranking Autopilot uses), each with an
                  honest fit label and a one-line reason. Nothing is sent.
- pass_brand():   a brand they removed: matching never suggests it again (notes.passed_brand_ids, read by Thanos).
- set_never_pitch(): categories they never want pitched (prefs.avoid_categories, read by Thanos via brand_blocked).
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from psycopg2.extras import RealDictCursor

# Detected niche words that aren't onboarding ids map to the nearest one.
NICHE_ALIASES = {
    "makeup": "beauty", "cosmetics": "beauty", "nails": "beauty", "grooming": "beauty", "fragrance": "beauty",
    "pets": "pet", "parenting": "baby", "mom": "baby", "family": "baby", "kids": "baby",
    "food_beverage": "food", "cooking": "food", "recipes": "food", "drinks": "food",
    "gym": "fitness", "sports": "fitness", "athleisure": "activewear",
    "home_decor": "home", "interior": "home", "diy": "home",
    "entertainment": "lifestyle", "music": "lifestyle", "podcasts": "lifestyle", "comedy": "lifestyle",
    "vlog": "lifestyle", "education": "lifestyle",
    "games": "gaming", "technology": "tech", "gadgets": "tech",
    "eco": "sustainable", "sustainability": "sustainable",
}

# "Never pitch me" options: keys services.polly_prefs.CATEGORY_WORDS understands.
NEVER_PITCH_OPTIONS = [
    ("household", "🧽 Cleaning & household"), ("alcohol", "🍷 Alcohol"), ("supplements", "💊 Supplements"),
    ("food", "🍽️ Food & drinks"), ("pets", "🐾 Pet brands"), ("baby", "🍼 Baby & parenting"),
    ("tech", "💻 Tech & gadgets"), ("gaming", "🎮 Gaming"), ("fitness", "💪 Fitness"),
    ("fashion", "👗 Fashion"), ("jewelry", "💍 Jewelry"), ("home", "🏡 Home decor"),
    ("travel", "✈️ Travel"), ("automotive", "🚗 Cars"),
]
NEVER_PITCH_KEYS = {k for k, _ in NEVER_PITCH_OPTIONS}


def _clean_niches(values: List[Any]) -> List[str]:
    from services.creator_niches import MAX_NICHES, clean_niches
    mapped = []
    for v in values or []:
        key = re.sub(r"[^a-z_]+", "_", str(v or "").strip().lower()).strip("_")
        mapped.append(NICHE_ALIASES.get(key, key))
    return clean_niches(mapped)[:MAX_NICHES]


def _bio_draft(full_name: str, niches: List[str], raw_bio: str, country: str) -> str:
    """One honest line brands read first. Built from facts we have, never invented."""
    labels = {"food": "food", "home": "home", "baby": "parenting", "pet": "pet", "tech": "tech"}
    words = [labels.get(n, n) for n in niches[:2]]
    if not words:
        return ""
    niche = " & ".join(words)
    line = f"{niche[:1].upper()}{niche[1:]} creator"
    if country:
        line += f" based in {country}"
    line += "."
    # Keep a short, plain first sentence of their own bio when it reads like prose (no handles, emails, links).
    first = re.split(r"[\n.!?|]", raw_bio or "")[0].strip()
    if (12 <= len(first) <= 90 and not re.search(r"[@/]|https?:|\.com|email|business|collab", first, re.I)
            and re.search(r"[a-zA-Z]{3,}", first) and sum(ch.isalpha() for ch in first) > len(first) * 0.6):
        line += f" {first[:1].upper()}{first[1:]}."
    return line[:200]


def preview(conn, user_id: int) -> Dict[str, Any]:
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("""
        SELECT c.id AS creator_id, c.social_handle, c.social_platform, c.followers_count, c.image_profile,
               c.creator_niches, c.bio, u.first_name, u.last_name, u.country,
               p.handle, p.primary_platform, p.full_name, p.raw_bio, p.follower_count, p.post_count,
               p.primary_niche, p.secondary_niches, p.recent_posts, p.vision_analysis_status
        FROM users u
        LEFT JOIN creators c ON c.user_id = u.id
        LEFT JOIN creator_profile_data p ON p.user_id = u.id
        WHERE u.id = %s
        ORDER BY p.scraped_at DESC NULLS LAST
        LIMIT 1""", (user_id,))
    row = cur.fetchone() or {}
    detected = _clean_niches([row.get("primary_niche")] + list(row.get("secondary_niches") or []))
    chosen = _clean_niches(list(row.get("creator_niches") or []))
    niches = chosen or detected
    full_name = (row.get("full_name") or " ".join(
        x for x in [row.get("first_name"), row.get("last_name")] if x) or "").strip()
    posts = row.get("recent_posts") or []
    country = (row.get("country") or "").strip()
    return {
        "handle": row.get("handle") or row.get("social_handle") or "",
        "platform": row.get("primary_platform") or row.get("social_platform") or "",
        "full_name": full_name,
        "avatar": row.get("image_profile") or "",
        "followers": int(row.get("follower_count") or row.get("followers_count") or 0),
        "posts_read": len(posts) if isinstance(posts, list) else 0,
        "country": country,
        "niches": niches,
        "detected_niches": detected,
        "bio": (row.get("bio") or "").strip() or _bio_draft(full_name, niches, row.get("raw_bio") or "", country),
        "bio_drafted": not (row.get("bio") or "").strip(),
        "analysis_ready": (row.get("vision_analysis_status") or "") in ("success", "text") or bool(detected),
        "never_pitch_options": [{"id": k, "label": label} for k, label in NEVER_PITCH_OPTIONS],
    }


def _fit_label(card: Dict[str, Any]) -> str:
    score = int(card.get("match_score") or 0)
    if score >= 75 or card.get("thanos_level") == 0 and score >= 60:
        return "Strong fit"
    if score >= 55:
        return "Good fit"
    return "Worth a try"


# A first week of outreach: the trial ramp (services/polly_autopilot TRIAL_RAMP 3, 4, then 5 a day) over 7 days.
FIRST_WEEK_SENDS = 3 + 4 + 5 * 5
POOL_N = 40


def first_brands(conn, creator_id: int, n: int = 4) -> Dict[str, Any]:
    """The first brands to show, plus the assistant's first week for this creator, counted from the same ranking:
    brands lined up, how many have a checked contact, pitches it would send in week one, and their follow-ups."""
    from services.thanos import rank
    ranking = rank(conn, creator_id, surface="polly", n=max(n, POOL_N))
    cards = list(getattr(ranking, "brands", None) or [])
    out = []
    for card in cards[:n]:
        out.append({
            "id": card["id"], "name": card.get("name"), "slug": card.get("slug"), "logo": card.get("logo_url"),
            "category": card.get("category"), "reason": card.get("reply_reason") or "",
            "fit": _fit_label(card), "has_contact": bool(card.get("has_email_contact")),
        })
    with_email = sum(1 for c in cards if c.get("has_email_contact"))
    week = min(with_email, FIRST_WEEK_SENDS)
    return {
        "brands": out,
        "pipeline": {"sourced": len(cards), "emails_found": with_email, "pitches_week": week, "follow_ups": week},
    }


def pass_brand(conn, creator_id: int, brand_id: int) -> None:
    from services.polly_memory import load_thread, save_thread
    thread = load_thread(conn, creator_id)
    notes = dict(thread.get("notes") or {})
    passed = [int(i) for i in notes.get("passed_brand_ids") or [] if str(i).isdigit() and int(i) != brand_id]
    notes["passed_brand_ids"] = (passed + [int(brand_id)])[-200:]
    save_thread(conn, creator_id, thread.get("messages") or [], thread.get("suggested_brands") or [], notes=notes)


def set_never_pitch(conn, creator_id: int, categories: List[str]) -> List[str]:
    from services.polly_memory import load_thread, save_thread
    from services.polly_prefs import get_prefs, merge_prefs

    keys = [c for c in dict.fromkeys(str(c).strip().lower() for c in categories or []) if c in NEVER_PITCH_KEYS]
    thread = load_thread(conn, creator_id)
    notes = dict(thread.get("notes") or {})
    current = get_prefs(notes)
    others = [c for c in current.get("avoid_categories") or [] if c not in NEVER_PITCH_KEYS]
    prefs = get_prefs(notes)
    if others + keys:
        prefs["avoid_categories"] = others + keys
    else:
        prefs.pop("avoid_categories", None)
    notes = merge_prefs({**notes, "prefs": prefs}, {})
    save_thread(conn, creator_id, thread.get("messages") or [], thread.get("suggested_brands") or [], notes=notes)
    return keys
