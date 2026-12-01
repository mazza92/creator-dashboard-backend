"""Atlas: Newcollab's brand database core, the single source of truth for whether a brand is real, unique and
safe to pitch. Thanos decides *which* brand a creator should pitch; Atlas decides *whether* a brand may be shown or
pitched at all.

Week 1 (Dec 2026):
- identity     one brand, one row: site keys, core names, duplicate clusters, find_existing() before any insert
- contacts     what kind of inbox the contact is (role / person / generic / support / junk / missing)
- eligibility  deterministic level per brand (hidden / directory / pitchable) with reasons; no LLM decides
- store        brand_eligibility table, recomputed by cron (/api/atlas/cron/recompute); Thanos joins it

Rollout: one shadow run on Dec 1 2026 (levels computed, Thanos ignoring them), reviewed, rules fixed, then enforced.
Kill switch: ATLAS_ENFORCE=0.

Every writer that inserts a brand calls identity.find_existing() first. Later weeks: ranked brand_contacts, per-field
evidence, and moving every writer onto one write path.
"""

from services.atlas.contacts import classify as classify_contact  # noqa: F401
from services.atlas.eligibility import DIRECTORY, HIDDEN, LEVELS, PITCHABLE, evaluate  # noqa: F401
from services.atlas.identity import core_name, duplicate_map, find_existing, site_key  # noqa: F401
from services.atlas.store import enforced, ensure_table, level_of, recompute, summary  # noqa: F401
