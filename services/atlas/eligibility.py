"""Atlas eligibility: one deterministic answer to "may Newcollab show / pitch this brand?", with reasons.

Levels (best last):
- hidden     never shown or matched: a duplicate of another brand, or unsafe (adult, CBD, gambling, ...)
- directory  shown in the directory, never pitched by email: no inbox we can use (missing, junk, invalid,
             bounced, do-not-contact) or not a real store of its own
- pitchable  Polly and Autopilot may pitch it (services.deliverability still verifies the inbox before each send)

This is separate from `status` (published / draft): status says the team reviewed the brand for the directory;
eligibility says whether pitching it is safe. Publishing through any path (admin, roster spotlight, CSV) can no
longer make a bad brand pitchable, because Thanos reads this level.

No LLM decides anything here. "Has live ads" is deliberately NOT required (unlike services.brand_quality_gate for
the hotlist): Dec 2026 data, 120 days of pitches, brands with creator-style ads got 0.57% replies vs 0.66% for
brands with no ad signal. Signals earn weight in Thanos from replies, not here.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from services.atlas import contacts as C

HIDDEN, DIRECTORY, PITCHABLE = "hidden", "directory", "pitchable"
LEVELS = (HIDDEN, DIRECTORY, PITCHABLE)
BAD_EMAIL = ("invalid", "bounced", "undeliverable", "risky", "do_not_contact")


# Store problems that don't stop a pitch (Dec 2026 shadow run): Aniise sells from its myshopify.com store and
# Drunk Elephant had no website on file, and both had replied to creators.
_STORE_OK = ("no website", "myshopify.com")


def evaluate(brand: Dict[str, Any], duplicate_of: Optional[int] = None,
             override: Optional[str] = None) -> Dict[str, Any]:
    """{'level', 'reasons': [...], 'contact_kind', 'duplicate_of'} for one pr_brands row. Pure.

    ``override`` is the admin's decision in the brand-quality admin (brand_quality_checks.override):
    'approved' clears the safety and store checks (an admin looked: not unsafe, a real store), 'rejected' hides
    the brand. Duplicates and the inbox are never overridden here: fix the data instead."""
    from services.brand_quality_gate import safety_flags, store_problem

    reasons = []
    kind, why = C.classify(brand.get("contact_email"))
    approved = override == "approved"
    if override == "rejected":
        reasons.append("rejected by admin")
    if duplicate_of:
        reasons.append(f"duplicate of brand {int(duplicate_of)}")
    flags = [] if approved else safety_flags(brand.get("brand_name"), brand.get("category"),
                                             brand.get("description"), brand.get("hero_product"),
                                             website=brand.get("website"))
    if flags:
        reasons.append("unsafe: " + "; ".join(flags))
    if reasons:
        return {"level": HIDDEN, "reasons": reasons, "contact_kind": kind, "duplicate_of": duplicate_of}

    status = str(brand.get("email_status") or "").strip().lower()
    if kind in (C.MISSING, C.JUNK):
        reasons.append(why)
    elif status in BAD_EMAIL:
        reasons.append(f"inbox {status}")
    elif int(brand.get("email_bounce_count") or 0) > 0 and status not in ("valid", "catch-all"):
        reasons.append("inbox bounced, not re-verified since")
    problem = None if approved else store_problem(brand.get("website"), hero_product=brand.get("hero_product"),
                                                   description=brand.get("description"))
    if problem and not any(ok in problem for ok in _STORE_OK):
        reasons.append(problem)
    level = DIRECTORY if reasons else PITCHABLE
    return {"level": level, "reasons": reasons, "contact_kind": kind, "duplicate_of": None}
