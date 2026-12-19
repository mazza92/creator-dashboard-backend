"""Last check before Autopilot sends a pitch to a brand (Dec 2026 send audit).

Every path that queues a pitch (Polly's writer, the creator's own template, gig applications, hand edits) ends in
the same send loop, so this sits there. Two kinds of result:

- fixes:   safe, mechanical repairs applied before sending (a paid-UGC subject on a pitch with no rate line).
- holds:   problems a brand must never see. The pitch is not sent; the creator is told what to fix.

The audit that started this (1,567 sends, Dec 6-13): a template greeting the creator by her own name ("Hi Diksha"),
another brand's name left in a template ("Hi Poppy & Peonies team" sent to Solawave, "a big fan of Everlane" sent
to ADEAM), unfilled {{followers}} slots, "Paid UGC" subjects on gifted asks, and inboxes like accessibility@.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional, Tuple

# Inboxes no brand reads for creator pitches.
WRONG_INBOX = re.compile(
    r"^(no-?reply|donotreply|do-not-reply|privacy|legal|careers|jobs|recruiting|hr|abuse|security|billing|"
    r"invoices?|accounts?payable|returns|orders?|accessibility|dpo|gdpr|unsubscribe|webmaster|postmaster|"
    r"mailer-daemon|investors?|ir)@", re.I)

PLACEHOLDER = re.compile(r"\{\{[^}]*\}\}|\{\{|\}\}|\[(?:[A-Z][A-Z ,'/]{2,}|your [a-z ]+|brand(?: name)?|name)\]|"
                         r"<\s*(?:brand|name|product)\s*>", re.I)
PAID_SUBJECT = re.compile(r"(?i)^paid ugc\b")
RATE_LINE = re.compile(r"(?im)^rate:")
GREETING = re.compile(r"^\s*(?:hi|hello|hey|dear)\s+([^,!\n]{1,60}?)\s*(?:,|!|\n|$)", re.I)
GENERIC_GREETING = {"there", "team", "all", "everyone", "friends", "you"}


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(text or "").lower())


def _brand_key(name: str) -> str:
    return _norm(re.sub(r"\s*\((?:US|UK|EU|CA|AU|USA|Global|International)\)\s*$", "", str(name or ""), flags=re.I))


def _names_brand(text: str, brand: str) -> bool:
    """True when ``text`` refers to the brand (full name, or its first distinctive word)."""
    key, t = _brand_key(brand), _norm(text)
    if not key or not t:
        return False
    if key in t or t in key:
        return True
    words = [w for w in re.findall(r"[a-z0-9]+", str(brand or "").lower()) if len(w) >= 4 and w not in ("team", "beauty", "skin", "care")]
    return any(w in t for w in words)


def greeting_name(body: str) -> str:
    m = GREETING.match(str(body or ""))
    return m.group(1).strip() if m else ""


def fix_greeting(body: str, brand: str, creator_first: str = "") -> str:
    """A pitch the creator sends by hand that opens with another brand ("Hi Chomps Team," to etee) or their own
    name: the greeting is rewritten to "Hi {brand} team," and the rest is left exactly as written (Dec 2026)."""
    body = str(body or "")
    m = GREETING.match(body)
    brand = re.sub(r"\s*\((?:US|UK|EU|CA|AU|USA|Global|International)\)\s*$", "", str(brand or ""), flags=re.I).strip()
    if not m or not brand:
        return body
    greet = m.group(1).strip()
    bare = re.sub(r"(?i)\s+team$", "", greet).strip()
    first = _norm(creator_first)
    wrong_brand = bool(re.search(r"(?i)\bteam$", greet)) and _norm(bare) not in GENERIC_GREETING | {""} \
        and not _names_brand(bare, brand)
    own_name = bool(first) and _norm(bare) == first and not _names_brand(bare, brand)
    if not (wrong_brand or own_name):
        return body
    return body[:m.start(1)] + f"{brand} team" + body[m.end(1):]


def check(item: Dict[str, Any], *, creator_first: str = "", other_brands: Iterable[str] = ()) -> Dict[str, Any]:
    """{'subject', 'body', 'fixes': [...], 'holds': [...]} for one queued pitch."""
    subject = str(item.get("subject") or "")
    body = str(item.get("body") or "")
    brand = str(item.get("brand_name") or "")
    to_email = str(item.get("to_email") or "")
    fixes: List[str] = []
    holds: List[str] = []

    if WRONG_INBOX.match(to_email):
        holds.append(f"wrong_inbox:{to_email.split('@')[0].lower()}")

    for where, text in (("subject", subject), ("body", body)):
        m = PLACEHOLDER.search(text)
        if m:
            holds.append(f"placeholder:{m.group(0)[:30]}")
            break

    greet = greeting_name(body)
    if greet:
        g = _norm(greet)
        first = _norm(creator_first)
        bare = re.sub(r"(?i)\s+team$", "", greet).strip()
        if first and _norm(bare) == first and not _names_brand(bare, brand):
            holds.append(f"greets_creator:{greet}")
        elif re.search(r"(?i)\bteam$", greet) and _norm(bare) not in GENERIC_GREETING | {""} \
                and not _names_brand(bare, brand):
            holds.append(f"greets_other_brand:{greet}")
        elif g in GENERIC_GREETING:
            pass

    target = _brand_key(brand)
    for other in other_brands or ():
        key = _brand_key(other)
        name = str(other or "").strip()
        if not key or len(key) < 5 or key == target or key in target or target in key:
            continue
        if re.search(rf"(?<![\w&]){re.escape(name)}(?![\w&])", body):
            holds.append(f"names_other_brand:{name}")
            break

    if PAID_SUBJECT.match(subject) and not RATE_LINE.search(body):
        product = ""
        meta_product = item.get("product") or ""
        if isinstance(meta_product, str):
            product = meta_product.strip()
        subject = f"Video idea for {product or brand}".strip()
        fixes.append("paid_subject_without_rate")

    return {"subject": subject, "body": body, "fixes": fixes, "holds": holds}


HOLD_MESSAGES: Dict[str, str] = {
    "placeholder": "it still has template text that wasn't filled in ({x})",
    "greets_creator": "it opens with \"Hi {x}\", which is your own name, not the brand",
    "greets_other_brand": "it opens with \"Hi {x}\", which is a different brand",
    "names_other_brand": "it mentions {x}, a different brand",
    "wrong_inbox": "the only address we have is a {x}@ inbox, which brands don't read for collabs",
    "off_niche": "it's a {x} brand, and nothing in your niches or content says {x}",
}


def explain(holds: List[str]) -> str:
    out = []
    for h in holds:
        kind, _, x = h.partition(":")
        msg = HOLD_MESSAGES.get(kind)
        if msg:
            out.append(msg.format(x=x))
    return "; ".join(out)
