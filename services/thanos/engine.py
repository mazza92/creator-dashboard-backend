"""Thanos engine: the one ranking every Newcollab feature reads to choose brands for a creator.

    rank(conn, creator_id, surface="polly", n=6) -> Ranking

Steps, the same for every surface:
1. Profile: niches, size, country, scrape, what they already pitched (services.thanos.profile).
2. Candidates from the directory, level by level (the ladder) until `n` good brands are found. A brand is in a
   niche when its category is that niche or Gemini tagged it with that niche (pr_brands.match_niches, see
   services.thanos.brand_tags: a luggage brand filed under fashion is still a travel brand).
   Creators with niches (strict, Nov 26 2026: a travel creator got 65 beauty brands out of 71 because the ladder
   topped up with brands that reply to anyone):
     L0 their niches, within 5x their size
     L2 their niches, any size (out-of-reach brands score low)
     L5 brands they pitched 60+ days ago, no reply, no "no": a follow-up, not a first pitch
   Never another niche: a short list says so (Ranking.niche_short) instead of filling up with off-niche brands.
   Starters (a new Pro creator before their first reply or 40th pitch, services.thanos.starter) get one more
   step first: brands in their niches that answered creators on Newcollab or opened a creator's kit (Dec 2026:
   replies alone exist only in beauty and skincare; kit opens reach every niche), so a random sample can't hide
   them. Replied brands still outrank brands that only looked (starter weights in services.thanos.model).
   Creators with no niche yet (and explicit category searches with none) keep the wide ladder:
     L0 / L1 neighbouring categories / L2 / L3 any category with replies or roster picks / L4 new in 14 days
   Every level drops brands that can't be pitched: no inbox (or no form, per surface), bounced, not accepting,
   sensitive categories, brands that never fit them (parenting/CBD, optical, wigs, gender lanes), their Polly
   "never pitch" preferences, and brands proven cold.
3. Score: reply chance (services.thanos.model) from live signals (services.thanos.signals).
4. Order: Thompson draw on reply chance (exploration), then mix categories so one category can't fill a list.
   Starters get no exploration: their list is ordered on reply chance alone, with starter weights.

`level` and `note` say how far down the ladder the list went, so Polly can be honest ("close to your niche").
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Dict, Iterable, List, Optional, Sequence

from services.thanos import country_focus as CF
from services.thanos import model as M
from services.thanos import signals as S
from services.thanos.profile import CreatorProfile, load_profile
from services.thanos.starter import STARTER_SURFACES, starter_phase

# Who may be returned, per surface.
#   email: a deliverable inbox (pitching surfaces)
#   contact: an inbox, an application form, or an open roster (browsing surfaces)
SURFACES: Dict[str, Dict[str, Any]] = {
    "polly": {"require": "email", "include_saved": False},
    "first_matches": {"require": "email", "include_saved": False},
    "autopilot": {"require": "email", "include_saved": True},
    "plan": {"require": "email", "include_saved": True},
    "for_you": {"require": "contact", "include_saved": False},
    # Creator home grid (Dec 2026): every card can be emailed or handed to the assistant; saved brands stay.
    "matches": {"require": "email", "include_saved": True},
    "hotlist": {"require": "email", "include_saved": False},
    "alternatives": {"require": "email", "include_saved": False, "explore": False},
    "checkin": {"require": "email", "include_saved": False},
    "email": {"require": "email", "include_saved": False},
    "search": {"require": "contact", "include_saved": True, "explore": False},
    # No creator (public AI-assistant connectors): any published brand open to creators; Polly pitches after signup.
    "public": {"require": "any", "include_saved": True, "explore": False},
}

MIN_FIT = 35            # fit floor on the first levels (For You's growth_match floor)
WIDE_MIN_FIT = 25       # fit floor once the ladder goes wide
PER_LEVEL = 300         # candidates read per level
FRESH_DAYS = 14
STARTER_CROWDED = 6     # proven brand already pitched by 6+ creators in 14 days: not in the starter's first step

LANE_RANK = {"core": 0, "related": 1, "wide": 2}

LEVEL_NOTES = {
    0: "",
    1: "close to your niche",
    2: "bigger brands, longer shot",
    3: "brands that answer creators",
    4: "new this week",
    5: "follow-up: pitched a while ago, no answer yet",
}

# Neighbouring categories for niches with few brands of their own (their own niche always comes first).
NEIGHBOURS = {
    "luxury": ["fashion", "jewelry", "beauty"],
    "travel": ["lifestyle", "luxury", "fashion"],
    "lifestyle": ["fashion", "home", "wellness"],
    "home": ["lifestyle", "food"],
    "jewelry": ["fashion", "luxury"],
    "fashion": ["jewelry", "activewear", "beauty"],
    "beauty": ["skincare", "haircare", "wellness"],
    "skincare": ["beauty", "haircare", "wellness"],
    "haircare": ["beauty", "skincare"],
    "wellness": ["supplements", "fitness", "food"],
    "supplements": ["wellness", "fitness", "food"],
    "fitness": ["activewear", "supplements", "wellness"],
    "activewear": ["fitness", "fashion"],
    "food": ["home", "wellness", "lifestyle"],
    "pet": ["home", "lifestyle"],
    "baby": ["home", "lifestyle", "wellness"],
    "tech": ["lifestyle", "home"],
    "gaming": ["tech"],
    "sustainable": ["home", "beauty", "fashion"],
}

_BAD_EMAIL_STATUSES = ("bounced", "invalid", "undeliverable", "risky")
_NONE = "__none__"  # placeholder for an empty SQL array


@dataclass
class Ranking:
    brands: List[Dict[str, Any]] = field(default_factory=list)
    level: int = 0                  # deepest ladder level used
    niche_short: bool = False       # fewer than asked: their niches have no more pitchable brands right now
    note: str = ""
    profile: Optional[CreatorProfile] = None
    considered: int = 0
    starter: bool = False           # ranked in starter mode (services.thanos.starter)

    def ids(self) -> List[int]:
        return [int(b["id"]) for b in self.brands]


def _get(row, key, default=None):
    if isinstance(row, dict):
        return row.get(key, default)
    return default


def _seed(creator_id: int, salt: str = "") -> str:
    return f"{creator_id}:{date.today().isoformat()}:{salt}"


def _contact_sql(require: str, atlas: bool = False) -> str:
    email_ok = (
        "NULLIF(TRIM(b.contact_email), '') IS NOT NULL "
        f"AND COALESCE(LOWER(b.email_status), '') NOT IN {_BAD_EMAIL_STATUSES!r} "
        "AND COALESCE(b.email_bounce_count, 0) = 0"
    )
    if atlas:
        # services.atlas: only an inbox Atlas calls pitchable (not junk / missing / not a real store).
        email_ok += " AND COALESCE(be.level, 'pitchable') = 'pitchable'"
    if require == "email":
        return f"AND {email_ok} AND COALESCE(b.accepting_pr, TRUE)"
    if require == "any":
        return "AND COALESCE(b.accepting_pr, TRUE)"
    return (f"AND (({email_ok}) OR NULLIF(TRIM(b.application_form_url), '') IS NOT NULL "
            "OR COALESCE(roster_demand.is_open, 0) > 0)")


def candidates_sql(require: str, *, categories: bool, reach_cap: bool, only_ids: bool, fresh: bool,
                   atlas: bool = False, focus: bool = False) -> str:
    from services.roster_demand import ROSTER_DEMAND_JOIN, ROSTER_DEMAND_SELECT
    where = [
        "COALESCE(b.status, 'published') = 'published'",
        "NOT (b.id = ANY(%(skip)s))",
        "LOWER(COALESCE(b.category, '')) <> ALL(%(excluded)s)",
    ]
    if atlas:
        where.append("COALESCE(be.level, 'pitchable') <> 'hidden'")  # duplicates, unsafe brands
    if categories:
        where.append("(LOWER(COALESCE(b.category, '')) = ANY(%(cats)s) "
                     "OR COALESCE(b.match_niches, ARRAY[]::text[]) && %(cats)s::text[])")
    if reach_cap:
        where.append("(%(cap)s <= 0 OR b.min_followers IS NULL OR b.min_followers <= %(cap)s)")
    if only_ids:
        where.append("b.id = ANY(%(ids)s)")
    if fresh:
        where.append(f"COALESCE(b.discovered_at, b.created_at) > NOW() - INTERVAL '{FRESH_DAYS} days'")
    return f"""
        SELECT b.id, b.slug, b.brand_name, b.logo_url, b.description, b.category, b.min_followers,
               b.max_followers, b.website, b.application_form_url, b.has_application_form, b.hero_product,
               b.target_audience, b.niches, b.regions, b.ships_to, b.contact_email, b.verified_contact,
               b.gifting_confirmed_at, b.gifting_signal, b.price_point, b.micro_friendly, b.avg_product_value, b.response_rate,
               b.cover_image_url, b.collaboration_type, b.payment_offered, b.match_niches,
               COALESCE(s.ugc_style, FALSE) AS ugc_style,
               {ROSTER_DEMAND_SELECT}
        FROM pr_brands b
        LEFT JOIN brand_ad_signals s ON s.brand_id = b.id
        {ROSTER_DEMAND_JOIN}
        {"LEFT JOIN brand_eligibility be ON be.brand_id = b.id" if atlas else ""}
        WHERE {' AND '.join(where)}
          {_contact_sql(require, atlas)}
        ORDER BY {"(b.website ILIKE ANY(%(focus_sites)s) OR COALESCE(b.regions::text, '') ILIKE ANY(%(focus_regions)s)) DESC," if focus else ""}
                 COALESCE(roster_demand.is_open, 0) DESC,
                 (b.gifting_confirmed_at IS NOT NULL OR COALESCE(s.ugc_style, FALSE)) DESC,
                 md5(concat_ws(':', b.id::text, %(seed)s))
        LIMIT %(limit)s
    """


def _atlas_on(conn) -> bool:
    """Read services.atlas eligibility when enforcement is on and its table exists (the Atlas cron creates it).
    Read-only check, never raises: without the table Thanos ranks exactly as before."""
    try:
        from services.atlas.store import enforced
        if not enforced() or conn is None or not hasattr(conn, "cursor"):
            return False
        cur = conn.cursor()
        cur.execute("SELECT to_regclass('brand_eligibility') IS NOT NULL")
        row = cur.fetchone()
        val = list(row.values())[0] if isinstance(row, dict) else (row[0] if row else False)
        return bool(val)
    except Exception as err:  # noqa: BLE001
        print(f"[Thanos] Atlas eligibility unavailable, ranking without it: {err}")
        try:
            conn.rollback()
        except Exception:
            pass
        return False


def _fetch(conn, sql: str, params: Dict[str, Any]) -> List[Dict[str, Any]]:
    from psycopg2.extras import RealDictCursor
    from services.thanos.db import fetch
    try:
        return [dict(r) for r in fetch(conn, sql, params, cursor_factory=RealDictCursor) or []]
    except Exception as err:  # noqa: BLE001
        print(f"[Thanos] candidate query failed: {err}")
        return []


def neighbours(categories: Iterable[str]) -> List[str]:
    from services.thanos.niches import FOR_YOU_RELATED_NICHES
    own = [str(c).lower() for c in categories or []]
    out: List[str] = []
    for c in own:
        for n in NEIGHBOURS.get(c, []) + list(FOR_YOU_RELATED_NICHES.get(c, [])):
            if n not in own and n not in out:
                out.append(n)
    return out


def _blocked(brand: Dict[str, Any], prof: CreatorProfile) -> bool:
    """Brands that never fit this creator, whatever their reply record."""
    from services.thanos.niches import _for_you_should_skip_brand
    card = {**brand, "name": brand.get("brand_name")}
    try:
        if _for_you_should_skip_brand(card, prof.interests, prof.scrape or None):
            return True
    except Exception as err:  # noqa: BLE001
        print(f"[Thanos] fit rules skipped: {err}")
    try:
        # Brands the creator removed (onboarding "first brands", Polly's "Not a fit"): never suggested again.
        passed = {int(i) for i in (prof.notes or {}).get("passed_brand_ids") or [] if str(i).isdigit()}
        if passed and int(brand.get("id") or 0) in passed:
            return True
    except (TypeError, ValueError):
        pass
    try:
        from services.polly_prefs import brand_blocked
        if brand_blocked(card, prof.notes):
            return True
    except Exception:  # noqa: BLE001
        pass
    return False


def _fit(brand: Dict[str, Any], prof: CreatorProfile) -> Dict[str, Any]:
    if prof.creator_id <= 0:
        return {}  # anonymous niche ranking (public connectors): no profile to fit against
    try:
        from services.fit_score_calculator import score_brand_for_creator
        card = {**brand, "name": brand.get("brand_name")}
        return score_brand_for_creator(prof.fit_profile or {}, card, interest_niches=prof.interests) or {}
    except Exception as err:  # noqa: BLE001
        print(f"[Thanos] fit score skipped: {err}")
        return {}


def _region_ok(brand: Dict[str, Any], prof: CreatorProfile) -> Optional[bool]:
    if not prof.country:
        return None
    ships = str(brand.get("ships_to") or "").strip()
    regions = brand.get("regions")
    if not ships and not regions:
        return None
    try:
        from services.creator_country import tokens_codes
        tokens = [t for t in str(ships).replace(";", ",").split(",") if t.strip()] if ships else []
        if isinstance(regions, (list, tuple)):
            tokens += [str(r) for r in regions]
        elif isinstance(regions, str) and regions.strip():
            tokens += [t for t in regions.split(",") if t.strip()]
        if not tokens:
            return None
        if any(str(t).strip().lower() in ("worldwide", "global", "international", "all") for t in tokens):
            return True
        return any(prof.country in tokens_codes(t) for t in tokens)
    except Exception:  # noqa: BLE001
        return None


def _reason(brand: Dict[str, Any], score: M.Score, ev: M.Evidence, band_ev: M.Evidence, prof: CreatorProfile) -> str:
    if score.reasons.get("recruiting"):
        return "Recruiting creators right now"
    # Dec 2026: creator-facing wording never counts replies. The evidence still drives the score.
    if band_ev.positive + band_ev.selected:
        return "Works with creators like you"
    if ev.positive + ev.selected:
        return "Active with creators recently"
    if ev.kit_opens:
        return f"Opened {int(ev.kit_opens)} creator kit{'s' if ev.kit_opens != 1 else ''}"
    if score.reasons.get("gifting"):
        return "Gifts creators and runs creator content"
    if M.reach_tier(brand.get("min_followers"), prof.followers) == 0 and prof.followers:
        return "Works with creators your size"
    return f"Fits your {brand.get('category') or 'niche'} content"


def _card(brand: Dict[str, Any], score: M.Score, fit: Dict[str, Any], level: int, reason: str) -> Dict[str, Any]:
    """A card every surface can read (For You / Polly / Autopilot shapes)."""
    name = brand.get("brand_name")
    email = (brand.get("contact_email") or "").strip()
    return {
        "id": int(brand["id"]),
        "slug": brand.get("slug"),
        "name": name,
        "brand_name": name,
        "logo": brand.get("logo_url"),
        "logo_url": brand.get("logo_url"),
        "cover_image_url": brand.get("cover_image_url"),
        "description": brand.get("description"),
        "category": brand.get("category"),
        "website": brand.get("website"),
        "hero_product": brand.get("hero_product"),
        "target_audience": brand.get("target_audience"),
        "min_followers": brand.get("min_followers"),
        "max_followers": brand.get("max_followers"),
        "micro_friendly": brand.get("micro_friendly"),
        "price_point": brand.get("price_point"),
        "avg_product_value": brand.get("avg_product_value"),
        "regions": brand.get("regions"),
        "brand_niches": brand.get("niches"),
        "match_niches": list(brand.get("match_niches") or []),
        "application_form_url": brand.get("application_form_url"),
        "has_application_form": brand.get("has_application_form"),
        "has_email_contact": bool(email),
        "gifting_signal": brand.get("gifting_signal"),
        "gifting_confirmed": bool(brand.get("gifting_confirmed_at")),
        "ugc_style": bool(brand.get("ugc_style")),
        "response_rate": brand.get("response_rate"),
        "roster_hunger": brand.get("roster_hunger") or 0,
        "roster_is_open": brand.get("roster_is_open") or 0,
        "roster_fill_count": brand.get("roster_fill_count") or 0,
        "roster_fill_target": brand.get("roster_fill_target") or 0,
        "roster_slot_limit": brand.get("roster_slot_limit") or 0,
        "roster_spotlighted": brand.get("roster_spotlighted") or 0,
        "match_score": int(fit.get("overall_score") or 0) if fit else 0,
        "fit_tier": fit.get("tier") if fit else None,
        "reply_chance": round(score.p, 4),
        "reply_band": score.band,
        "reply_reason": reason,
        "thanos_level": level,
        "thanos_lane": "followup" if level == 5 else ("core" if level == 0 else ("related" if level < 3 else "wide")),
        "source": "thanos",
    }


def _mix(cards: List[Dict[str, Any]], max_share: float = 0.5) -> List[Dict[str, Any]]:
    """Keep the order, but no category takes more than half the first slots while others are waiting."""
    if len(cards) < 4:
        return cards
    out: List[Dict[str, Any]] = []
    waiting = list(cards)
    counts: Dict[str, int] = {}
    while waiting:
        limit = max(2, int((len(out) + 1) * max_share + 0.5))
        pick = next((c for c in waiting if counts.get(str(c.get("category") or "").lower(), 0) < limit), waiting[0])
        waiting.remove(pick)
        key = str(pick.get("category") or "").lower()
        counts[key] = counts.get(key, 0) + 1
        out.append(pick)
    return out


def rank(conn, creator_id: int, surface: str = "polly", n: int = 6, *,
         exclude_ids: Sequence[int] = (), notes: Optional[Dict] = None, scrape: Optional[Dict] = None,
         categories: Optional[Sequence[str]] = None, only_ids: Optional[Sequence[int]] = None,
         max_level: int = 5, explore: Optional[bool] = None, profile: Optional[CreatorProfile] = None) -> Ranking:
    """The brands this creator should see or pitch next, best first. Never raises; an empty Ranking only when
    the directory has nothing pitchable left for them at any level."""
    cfg = SURFACES.get(surface, SURFACES["polly"])
    explore = cfg.get("explore", True) if explore is None else explore
    try:
        prof = profile or load_profile(conn, creator_id, notes=notes, scrape=scrape)
    except Exception as err:  # noqa: BLE001
        print(f"[Thanos] profile failed creator={creator_id}: {err}")
        prof = CreatorProfile(creator_id=int(creator_id))
    stats = S.load(conn)
    out = Ranking(profile=prof)
    starter = None
    if only_ids is None and surface in STARTER_SURFACES:
        starter = starter_phase(conn, prof.creator_id)
    if starter:
        explore = False
        out.starter = True

    atlas = _atlas_on(conn)
    focus = CF.focus_of(prof.notes)  # 'focus on Canadian brands' (Polly save_profile_facts.brand_country)
    skip = {int(i) for i in exclude_ids or [] if str(i).isdigit()}
    if only_ids is None:  # scoring named brands never hides them
        skip |= set(prof.pitched_ids)
        if not cfg.get("include_saved"):
            skip |= prof.saved_ids
    core = [str(c).lower() for c in (categories or prof.categories or [])]
    near = neighbours(core)
    core_set, near_set = set(core), set(near)

    def lane_of(brand: Dict[str, Any]) -> str:
        """The creator's own niches first, then neighbouring ones, then everything else, at every level."""
        cat = str(brand.get("category") or "").lower()
        tags = {str(t).lower() for t in (brand.get("match_niches") or [])}
        if not core_set or cat in core_set or tags & core_set:
            return "core"
        return "related" if cat in near_set or tags & near_set else "wide"

    proven = [bid for bid, ev in stats.brand.items() if ev.positive + ev.selected > 0]
    cap = int(prof.followers * M.STRETCH) if prof.followers else 0
    seed = _seed(prof.creator_id, surface)
    engaged: List[int] = []

    if core:
        # Strict: their niches only, nearby sizes first, then any size. Accuracy over volume.
        ladder = [
            (0, dict(categories=True, reach_cap=True, only_ids=False, fresh=False), core),
            (2, dict(categories=True, reach_cap=False, only_ids=False, fresh=False), core),
        ]
        engaged = [bid for bid, ev in stats.brand.items() if ev.positive + ev.selected > 0 or ev.kit_opens > 0]
        if starter and engaged:
            # Starters: brands in their niches that replied to or looked at creators come first, fetched by id.
            ladder.insert(0, (0, dict(categories=True, reach_cap=True, only_ids=True, fresh=False, proven=True), core))
    else:
        ladder = [
            (0, dict(categories=False, reach_cap=True, only_ids=False, fresh=False), core),
            (1, dict(categories=True, reach_cap=True, only_ids=False, fresh=False), near),
            (2, dict(categories=True, reach_cap=False, only_ids=False, fresh=False), core + near),
            (3, dict(categories=False, reach_cap=False, only_ids=True, fresh=False), None),
            (4, dict(categories=False, reach_cap=False, only_ids=False, fresh=True), None),
        ]
    if only_ids is not None:
        ladder = [(0, dict(categories=False, reach_cap=False, only_ids=True, fresh=False), None)]

    picked: Dict[int, Dict[str, Any]] = {}
    group: Dict[int, tuple] = {}  # brand id -> (level, lane rank): mixing never crosses these
    for level, shape, cats in ladder:
        if level > max_level or len(picked) >= n:
            break
        if shape["categories"] and not cats:
            continue
        first_step = bool(shape.get("proven"))
        ids = list(only_ids) if only_ids is not None else (engaged if first_step else proven if level == 3 else [])
        if shape["only_ids"] and not ids:
            continue
        sql_shape = {k: v for k, v in shape.items() if k != "proven"}
        rows = _fetch(conn, candidates_sql(cfg["require"], atlas=atlas, focus=bool(focus), **sql_shape), {
            "skip": list(skip | set(picked)) or [0], "excluded": prof.excluded_categories or [_NONE],
            "cats": cats or [_NONE], "cap": cap, "ids": [int(i) for i in ids] or [0],
            "seed": seed, "limit": PER_LEVEL, **CF.sql_params(focus),
        })
        out.considered += len(rows)
        floor = MIN_FIT if level <= 2 else WIDE_MIN_FIT
        scored = []
        for brand in rows:
            bid = int(brand["id"])
            if bid in picked or _blocked(brand, prof):
                continue
            ev = stats.for_brand(bid)
            if M.is_cold(ev) and surface != "search":
                continue
            if first_step and ev.recent_load >= STARTER_CROWDED:
                continue  # crowded this fortnight: it can still come up later in the list, at its (lower) score
            lane = lane_of(brand)
            fit = _fit(brand, prof)
            fit_score = fit.get("overall_score") if fit else None
            # A niche the creator picked is never thrown out because their past posts are about something
            # else (new creators, niche changes, vague scrapes): the fit score just ranks it lower. Outside
            # their niches a deal-breaker still excludes the brand. (Nov 2026: a pet/baby creator lost every
            # pet and baby brand to "No pet content found in recent posts".)
            own_niche = lane == "core" and bool(core_set)
            if core_set and not own_niche and only_ids is None:
                continue  # strict: never another niche
            if fit.get("deal_breaker") and only_ids is None and not own_niche:
                continue
            if fit_score is not None and fit_score < (WIDE_MIN_FIT if own_niche else floor) and only_ids is None:
                continue
            try:
                from services.audience_fit import audience_mismatch, too_big_to_reply
                card = {**brand, "name": brand.get("brand_name")}
                if audience_mismatch(card, prof.scrape or None, prof.interests):
                    continue
                too_big = too_big_to_reply(card, {**(prof.scrape or {}), "followers_count": prof.followers})
            except Exception:  # noqa: BLE001
                too_big = False
            band_ev = stats.for_brand_band(bid, prof.band)
            facts = M.Facts(
                min_followers=brand.get("min_followers"), email=brand.get("contact_email") or "",
                name=brand.get("brand_name") or "",
                gifting_proof=bool(brand.get("gifting_confirmed_at") or brand.get("ugc_style")),
                recruiting=bool(brand.get("roster_is_open")) and (
                    not prof.roster_categories
                    or str(brand.get("category") or "").lower() in prof.roster_categories),
                verified_contact=bool(brand.get("verified_contact")), fit=fit_score, lane=lane,
                region_ok=_region_ok(brand, prof), too_big=too_big,
                country_focus=CF.multiplier(brand, focus) if focus else None)
            sc = M.score(facts, prof.followers, stats.total,
                         stats.for_category_band(brand.get("category"), prof.band), ev, band_ev,
                         explore_seed=f"{seed}:{bid}" if explore else None, starter=bool(starter))
            card = _card(brand, sc, fit, level, _reason(brand, sc, ev, band_ev, prof))
            card["thanos_lane"] = lane
            if starter:
                card["starter"] = True
            scored.append((LANE_RANK[lane], -sc.rank_value, card))
        scored.sort(key=lambda x: (x[0], x[1]))
        for lane_rank, _, card in scored:
            if len(picked) >= n:
                break
            picked[card["id"]] = card
            # The starter's first step keeps its own group, so mixing never moves those brands below others.
            group[card["id"]] = (-1 if first_step else level, lane_rank)
            out.level = max(out.level, level)

    if len(picked) < n and max_level >= 5 and prof.repitch_ids and only_ids is None:
        rows = _fetch(conn, candidates_sql(cfg["require"], categories=False, reach_cap=False, only_ids=True,
                                           fresh=False, atlas=atlas), {
            "skip": list(set(picked)) or [0], "excluded": prof.excluded_categories or [_NONE], "cats": [_NONE],
            "cap": 0, "ids": list(prof.repitch_ids), "seed": seed, "limit": n,
        })
        for brand in rows:
            if len(picked) >= n:
                break
            bid = int(brand["id"])
            ev = stats.for_brand(bid)
            sc = M.score(M.Facts(email=brand.get("contact_email") or "", name=brand.get("brand_name") or "",
                                 lane="wide"), prof.followers, stats.total,
                         stats.for_category_band(brand.get("category"), prof.band), ev, None)
            picked[bid] = _card(brand, sc, {}, 5, "Pitched a while ago, worth a follow-up")
            group[bid] = (5, LANE_RANK["wide"])
            out.level = 5

    # Ladder order is kept: categories are mixed only inside one level and lane, never pulled up from a wider one.
    ordered: List[Dict[str, Any]] = []
    for key in sorted(set(group.values())):
        ordered += _mix([c for c in picked.values() if group[c["id"]] == key])
    out.brands = ordered[:n]
    out.note = LEVEL_NOTES.get(out.level, "")
    out.niche_short = bool(core_set) and only_ids is None and len(out.brands) < n
    return out


def rank_for_niche(conn, category: str, n: int = 5, country: str = "", surface: str = "public") -> Ranking:
    """No creator account (public AI-assistant connectors): the same ranking for a niche, reply evidence first."""
    cat = str(category or "").strip().lower()
    from services.thanos.niches import excluded_categories_for
    prof = CreatorProfile(creator_id=0, interests=[cat], categories=[cat] if cat else [],
                          excluded_categories=excluded_categories_for([cat]), country=str(country or "").upper())
    return rank(conn, 0, surface=surface, n=n, profile=prof, max_level=1, explore=False)


def score_brands(conn, creator_id: int, brand_ids: Sequence[int], surface: str = "search",
                 notes: Optional[Dict] = None) -> Ranking:
    """Score specific brands (a brand the creator named, saved targets) without the ladder."""
    return rank(conn, creator_id, surface=surface, n=max(len(brand_ids), 1), only_ids=list(brand_ids),
                notes=notes, explore=False)


def ranking_digest(ranking: Ranking) -> str:
    """Stable fingerprint of a ranking (for caches)."""
    return hashlib.sha1(",".join(str(i) for i in ranking.ids()).encode()).hexdigest()[:12]
