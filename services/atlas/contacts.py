"""Atlas contacts: what kind of inbox a brand's contact email is, and whether a pitch may go to it at all.

Dec 2026, 120 days of creator pitches by inbox kind: PR / creator / marketing inboxes 1.12% replies, generic
(info@, hello@) 0.41%, customer support 0.66%. Support and generic inboxes stay pitchable (Thanos already ranks them
lower via model.inbox_rank, and support answers more than info@). What is never pitchable is an address that can't
reach the brand's marketing team at all:
- infrastructure we scraped by mistake (sentry.zipify.com on 9 brands, Newcollab's own domain, store builders),
- affiliate networks and placeholders,
- departments that never handle creators (privacy, legal, careers, no-reply, accounts payable).
"""

from __future__ import annotations

import re
from typing import Optional, Tuple

from services.thanos.model import _CREATOR_INBOX, _GENERIC_INBOX, _SERVICE_INBOX

# Kinds, best first. "junk" is never pitched.
ROLE, PERSON, GENERIC, SUPPORT, JUNK, MISSING = "role", "person", "generic", "support", "junk", "missing"

_JUNK_DOMAIN = re.compile(
    r"(^|\.)(sentry\.[a-z.]+|sentry-next\.[a-z.]+|wixpress\.com|example\.(com|org)|domain\.com|email\.com|"
    r"yourdomain\.com|yourstore\.com|test\.com|newcollab\.co|myshopify\.com|shopify\.com|klaviyo(mail)?\.com|"
    r"mailchimp\.com|sendgrid\.(net|com)|amazonaws\.com|cloudflare\.com|godaddy\.com|wordpress\.com|"
    r"squarespace\.com|affiliate-marketing\.group|affilinks\.io|awin\.com|shareasale\.com|impact\.com|"
    r"partnerize\.com|rakuten(marketing)?\.com|cj\.com|refersion\.com|sentry\.io)$")
_JUNK_LOCAL = re.compile(
    r"^(no-?reply|do-?not-?reply|donotreply|postmaster|mailer-daemon|abuse|webmaster|hostmaster|privacy|"
    r"dpo|gdpr|data[._-]?protection|legal|compliance|careers?|jobs|recruit(ing|ment)?|hr|talent|"
    r"accounts?[._-]?payable|invoices?|billing|unsubscribe|security|trust[._-]?(and[._-])?safety|"
    r"example|test|your(name|email)?|name|email|user)([._-].*)?$")
_FREEMAIL = re.compile(r"^(gmail|googlemail|yahoo|hotmail|outlook|live|icloud|me|aol|proton(mail)?|gmx)\.[a-z.]+$")
_EMAIL = re.compile(r"^[A-Za-z0-9._%+'-]+@([A-Za-z0-9-]+\.)+[A-Za-z]{2,}$")


def classify(email: Optional[str]) -> Tuple[str, str]:
    """(kind, reason) for a contact email. Pure."""
    raw = str(email or "").strip().lower()
    if not raw:
        return MISSING, "no contact email"
    if not _EMAIL.match(raw):
        return JUNK, "not a valid email address"
    local, domain = raw.rsplit("@", 1)
    if _JUNK_DOMAIN.search(domain):
        return JUNK, f"{domain} isn't the brand's own inbox"
    if _JUNK_LOCAL.match(local):
        return JUNK, f"{local}@ never handles creator pitches"
    if _CREATOR_INBOX.match(local):
        return ROLE, "PR / creator / marketing inbox"
    if _SERVICE_INBOX.match(local):
        return SUPPORT, "customer support inbox"
    if _GENERIC_INBOX.match(local):
        return GENERIC, "general inbox"
    if _FREEMAIL.match(domain):
        return PERSON, "personal address (free email)"
    return PERSON, "named person or other inbox"
