"""Pitches to local spots: short, review-video first, and the offer the creator actually makes.

Local owners read email between customers and many have no marketing help, so the pitch is ~70 words, plain
words, and sells what they get: short review-style videos they can post and run as ads. The offer follows the
creator's portfolio settings:

- invite: gifting on, no rates          -> a visit (or the pieces / meal), no fee
- paid:   rates, gifting off            -> 2 videos from their rate, usable in ads
- both:   rates and gifting on          -> start with a visit; ad versions from their rate

Never offers or mentions Google / Yelp reviews: incentivized reviews break those platforms' rules (and the FTC's).
"""
from __future__ import annotations

import hashlib
import re
from typing import Any, Dict, List, Optional

MAX_WORDS = 80            # links not counted
MAX_SUBJECT_WORDS = 6
MAX_FOLLOWUP_WORDS = 35
MAX_DM_WORDS = 45
STRONG_AUDIENCE = 5000
OFFERS = ("invite", "paid", "both")

_FORBIDDEN = re.compile(r"(?i)\b(google|yelp|tripadvisor|trustpilot)\s+(review|rating)s?\b|\b5[- ]star\b|"
                        r"\breview (?:on|for) (?:google|yelp)\b|\bleave (?:you )?a review\b")
_URL = re.compile(r"https?://\S+|\b[\w.-]+\.(?:com|co|net|io|app)/\S*", re.I)

# What the video is, per category. {thing} is the spot's subtype in plain words.
IDEAS = {
    "restaurant": ["an honest first-visit review: what I ordered, what it cost and what to get",
                   "a '3 dishes you have to try' video from my visit"],
    "cafe": ["a quick review of what to order and why it's worth the stop",
             "a 'my new favourite spot in {area}' video"],
    "spa": ["an honest first-visit review of your {thing}, start to finish",
            "a 'what it's really like' video of your {thing}"],
    "salon": ["my appointment as an honest review, with the before and after",
              "a 'what it's really like' video of my visit, with the result"],
    "fitness": ["an honest beginner review of my first class",
                "a 'trying {name} as a beginner' video"],
    "boutique": ["a try-on of a few pieces from your shop, as an honest review",
                 "a 'what I'd buy at {name}' video"],
}
THINGS = {"spa": "treatments", "salon": "services", "restaurant": "food", "cafe": "menu", "fitness": "classes",
          "boutique": "pieces"}
VISIT = {"restaurant": "a meal", "cafe": "a visit", "spa": "a treatment", "salon": "an appointment",
         "fitness": "a class", "boutique": "the pieces I feature"}
SUBJECTS = ["Video review of {name}?", "Videos for {name}?", "{name} x local creator", "Review video for {name}?"]
ASKS = ["Would a day next week work?", "Free one day next week?", "Want me to come by next week?"]


def words(text: str) -> int:
    return len(_URL.sub("", text or "").split())


def _pick(options: List[str], seed: str, offset: int = 0) -> str:
    h = int(hashlib.sha1(f"{seed}:{offset}".encode()).hexdigest(), 16)
    return options[h % len(options)]


def offer_for(creator: Dict[str, Any], requested: Optional[str] = None) -> Dict[str, Any]:
    """The creator's offer from their portfolio: rate = their lowest video rate."""
    rates = [int(float(creator.get(k) or 0)) for k in ("rates_reel", "rates_tiktok")
             if float(creator.get(k) or 0) > 0]
    rate = min(rates) if rates else 0
    gifting = creator.get("rates_gifted") is not False
    if requested == "paid" and rate:
        kind = "paid"
    elif requested == "invite" and gifting:
        kind = "invite"
    elif requested == "both" and rate and gifting:
        kind = "both"
    else:
        kind = "both" if (rate and gifting) else ("paid" if rate else "invite")
    return {"kind": kind, "rate": rate, "can_paid": bool(rate), "can_invite": gifting}


def _thing(spot: Dict[str, Any]) -> str:
    sub = str(spot.get("subtype") or "").replace("_", " ").lower().strip()
    cat = spot.get("category") or ""
    if cat == "restaurant" and sub.endswith(" restaurant") and sub != "restaurant":
        return sub.replace(" restaurant", " food")
    if cat == "fitness" and sub.endswith(" studio"):
        return sub.replace(" studio", " classes")
    if cat == "spa" and sub in ("medical spa", "day spa", "spa", "health spa"):
        return "treatments"
    if cat == "spa" and sub:
        return sub
    return THINGS.get(cat, "services")


def _niche(creator: Dict[str, Any]) -> str:
    raw = creator.get("creator_niches") or creator.get("niche") or ""
    first = raw[0] if isinstance(raw, list) and raw else str(raw).split(",")[0]
    first = re.sub(r"[\[\]\"']", "", str(first)).strip().lower()
    first = re.sub(r"\bcreator\b", "", first).strip()
    return first if first and len(first) < 30 else ""


def _first(creator: Dict[str, Any]) -> str:
    return str(creator.get("first_name") or "").strip().split(" ")[0].capitalize()


def _area(creator: Dict[str, Any], spot: Dict[str, Any]) -> str:
    city = str(creator.get("city") or "").split(",")[0].strip()
    return city or str(spot.get("locality") or "").strip()


def _kit(creator: Dict[str, Any]) -> str:
    slug = creator.get("kit_slug") or creator.get("username") or ""
    return f"https://newcollab.co/kit/{slug}" if slug else ""


def _followers(creator: Dict[str, Any]) -> Dict[str, Any]:
    n = 0
    try:
        n = int(float(creator.get("followers") or 0))
    except (TypeError, ValueError):
        n = 0
    return {"n": n, "platform": {"tiktok": "TikTok", "instagram": "Instagram"}.get(
        str(creator.get("platform") or "").lower(), "")}


def _fmt(n: int) -> str:
    return f"{n / 1000:.1f}K".replace(".0K", "K") if n < 1_000_000 else f"{n / 1_000_000:.1f}M"


def intro(creator: Dict[str, Any], spot: Dict[str, Any]) -> str:
    name, niche, area = _first(creator), _niche(creator), _area(creator, spot)
    who = f"I'm {name}, a {niche + ' ' if niche else ''}creator" if name else \
        f"I'm a {niche + ' ' if niche else ''}creator"
    if area:
        who += f" here in {area}"
    f = _followers(creator)
    if f["n"] >= STRONG_AUDIENCE:
        who += f" ({_fmt(f['n'])} followers{' on ' + f['platform'] if f['platform'] else ''})"
    return who + "."


def offer_line(offer: Dict[str, Any], spot: Dict[str, Any]) -> str:
    visit = VISIT.get(spot.get("category") or "", "a visit")
    if offer["kind"] == "paid":
        return f"My rate is ${offer['rate']} for 2 videos, and you can run them as ads."
    if offer["kind"] == "both":
        return f"Happy to start with {visit}, no fee. If you like the videos, ad versions start at ${offer['rate']}."
    return f"No fee, just {visit}."


def write(spot: Dict[str, Any], creator: Dict[str, Any], *, offer: Optional[str] = None,
          seed: str = "") -> Dict[str, Any]:
    """{subject, body, followup, dm, offer}: a ready pitch for one spot."""
    name = str(spot.get("name") or "there").strip()
    cat = spot.get("category") or "restaurant"
    seed = seed or f"{creator.get('id')}:{spot.get('id')}"
    of = offer_for(creator, offer)
    idea = _pick(IDEAS.get(cat, IDEAS["restaurant"]), seed).format(
        thing=_thing(spot), name=name, area=_area(creator, spot) or "town")
    get = ("You'd get 2 short videos to post on Instagram and TikTok and use in your ads."
           if of["kind"] != "paid" else "You'd get 2 short videos to post on Instagram and TikTok.")
    lines = [f"Hi {name} team,", "", f"{intro(creator, spot)} I'd love to film {idea}. {get}", "",
             offer_line(of, spot)]
    kit = _kit(creator)
    if kit:
        lines += ["", f"My videos: {kit}"]
    lines += ["", _pick(ASKS, seed, 1)]
    if _first(creator):
        lines.append(_first(creator))
    body = "\n".join(lines)
    subject = _pick(SUBJECTS, seed, 2).format(name=_short(name))
    followup = (f"Hi {name} team, just checking you saw my note about filming a review video for you. "
                f"Happy to work around your schedule.{' ' + _first(creator) if _first(creator) else ''}")
    dm_offer = {"invite": "no fee", "paid": f"from ${of['rate']}",
                "both": f"starting with a free visit, ad versions from ${of['rate']}"}[of["kind"]]
    dm = (f"Hi! {intro(creator, spot)} I'd love to film an honest review video of {name} for your page and ads "
          f"({dm_offer}). Open to it?")
    return {"subject": subject, "body": body, "followup": followup, "dm": dm, "offer": of}


def _short(name: str) -> str:
    """Subjects stay under 6 words: long names keep their first 3 words."""
    parts = name.split()
    return " ".join(parts[:3]) if len(parts) > 3 else name


def issues(pitch: Dict[str, Any]) -> List[str]:
    """What would make this pitch wrong to send. Empty = good."""
    out = []
    text = " ".join(str(pitch.get(k) or "") for k in ("subject", "body", "followup", "dm"))
    if _FORBIDDEN.search(text):
        out.append("mentions_platform_reviews")
    if words(pitch.get("body") or "") > MAX_WORDS:
        out.append("too_long")
    if len(str(pitch.get("subject") or "").split()) > MAX_SUBJECT_WORDS:
        out.append("subject_too_long")
    if words(pitch.get("followup") or "") > MAX_FOLLOWUP_WORDS:
        out.append("followup_too_long")
    if words(pitch.get("dm") or "") > MAX_DM_WORDS:
        out.append("dm_too_long")
    if re.search(r"\{\w+\}|\[[A-Z ]+\]", text):
        out.append("placeholder")
    return out
