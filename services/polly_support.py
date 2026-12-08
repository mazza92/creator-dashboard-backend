"""Creators asking for a person (Dec 2026): "email the team", "talk to a human", "contact support".

Polly used to answer these like any chat turn, with pitch check-ins and kit buttons. Now the turn answers with how to
reach the team and nothing else.
"""

from __future__ import annotations

import re

TEAM_EMAIL = "team@newcollab.co"

_WHO = r"(team|human|person|someone|somebody|support|founder|staff|newcollab|customer service|customer support|real person|agent)"
_ASK = r"(email|e-mail|mail|contact|talk|speak|reach|chat|message|write|call|get in touch|connect)"
_SUPPORT_RE = re.compile(
    rf"\b{_ASK}\b(?:\s+\w+){{0,4}}?\s+\b{_WHO}\b"           # "email the team", "talk to a real person"
    rf"|\b(support|help ?desk|customer service)\s+(email|address|contact)\b"  # "support email"
    rf"|^\s*(contact|support|help ?desk|customer service)\s*[?.!]*\s*$"      # just "support"
    rf"|\bhow (do|can) i (contact|reach|email) (you|newcollab|the team)\b",
    re.I,
)
# A brand is not the team: "email the brand", "contact a brand person" stay normal Polly turns.
_BRAND_RE = re.compile(r"\b(brand|brands|pr team|their team|marketing team|influencer team)\b", re.I)


def wants_team(text: str) -> bool:
    t = str(text or "").strip()
    if not t or len(t) > 220:
        return False
    if _BRAND_RE.search(t):
        return False
    return bool(_SUPPORT_RE.search(t))


def team_reply(first_name: str = "") -> str:
    hi = f"Sure, {first_name.strip()}." if (first_name or "").strip() else "Sure."
    return (
        f"{hi} You can reach the Newcollab team at **{TEAM_EMAIL}**. "
        "Send it from the email you use on Newcollab and say what's going on, so they can look at your account "
        "straight away.\n\n"
        "If it's about pitching, brands or your portfolio, you can also ask me right here."
    )
