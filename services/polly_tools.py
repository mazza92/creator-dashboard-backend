"""Polly's tools. Gemini decides which to call; the server runs them and owns the facts.

Every handler takes (state, args) and returns a JSON-safe dict the model reads.
UI output (cards, pitch, chips, paywall) is written onto the TurnState.
Credits, paywall and send-logging rules are enforced here, not by the model.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional

from services.polly import (
    apply_gifted_ask_to_pitch,
    apply_handle_revision_to_pitch,
    apply_location_to_pitch,
    apply_paid_ask_to_pitch,
    apply_work_samples_to_pitch,
    brand_names_agree,
    build_mailto,
    clean_sample_posts,
    cold_brand_chips,
    drop_pending_draft,
    drop_pitched,
    last_thread_pitch,
    mark_draft_pending,
    mark_pitched,
    mark_shown_brands,
    shown_brand_ids,
    next_unlock_brand,
    out_of_free_unlocks,
    parse_location_reply,
    paywall_unlock_chips,
    pitch_coach_line,
    pitch_confirm_chips,
    pitch_from_followup_response,
    pitch_from_package_response,
    pitch_has_placeholder,
    pitched_id_set,
    resolve_pitch_location,
    unmark_pitched,
)
import services.polly_tracker as tracker
from services import pro_offer
from services.polly_discovery import merge_notes_patch, paid_first, stated_niches
from services.polly_persona import (
    paywall_preview_lines,
    persona_cold_brand_warning,
    persona_followup_too_early,
    persona_paywall_say,
    persona_unlocks_after_send,
)
from services.polly_pitch_edit import apply_pitch_prefs, pitch_pref_inputs, revise_pitch
from services.polly_prefs import (
    PITCH_PREF_KEYS,
    add_deal_intent,
    clean_pitch_prefs,
    filter_brands_by_prefs,
    get_prefs,
    gifted_only,
    merge_prefs,
    pitch_prefs_line,
)
from services.polly_turn_state import TurnState, brand_card


def _routes():
    from routes import polly as routes_polly
    return routes_polly


def _int(value: Any) -> Optional[int]:
    try:
        out = int(value)
    except (TypeError, ValueError):
        return None
    return out or None


def _niche(state: TurnState) -> str:
    return str(
        (stated_niches(state.notes) or [None])[0]
        or (state.scrape or {}).get("primary_niche")
        or ""
    ).strip().lower()


def find_brand(state: TurnState, brand_id: Any = None, brand_name: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """A published directory row. A typed name always beats an id that names someone else."""
    lookup = _routes()._lookup_published_brand
    name = (brand_name or "").strip()
    bid = _int(brand_id)
    conn = state.db()
    by_id = lookup(conn, brand_id=bid) if bid else None
    if by_id and (not name or brand_names_agree(name, by_id.get("name"))):
        return by_id
    if name:
        by_name = lookup(conn, brand_name=name)
        if by_name and brand_names_agree(name, by_name.get("name")):
            return by_name
    return None


def _similar(state: TurnState, name: str) -> List[Dict[str, Any]]:
    try:
        return _routes()._lookup_similar_brands(
            name,
            scrape=state.scrape,
            notes=state.notes,
            creator=state.creator,
            creator_id=state.creator_id,
            exclude_ids=state.notes.get("pitched_brand_ids") or [],
        ) or []
    except Exception as err:
        print(f"[Polly] similar brands skipped: {err}")
        return []


# ----- tools ----------------------------------------------------------------

def search_directory(state: TurnState, args: Dict[str, Any]) -> Dict[str, Any]:
    name = str(args.get("name") or "").strip()
    if not name:
        return {"ok": False, "error": "name is required"}
    row = find_brand(state, brand_name=name)
    if row:
        state.show_brands([row])
        draft = state.draft()
        return {
            "ok": True,
            "found": True,
            "brand": brand_card(row),
            "already_pitched": state.is_pitched(row),
            "has_unsent_draft": bool(draft and brand_names_agree(draft.get("name"), row.get("name"))),
            "card_shown": True,
        }
    similar = _similar(state, name)
    if similar:
        state.show_brands(similar)
    requested = {}
    try:
        from services.atlas.brand_requests import record
        requested = record(state.db(), state.creator_id, name)
    except Exception as err:  # noqa: BLE001 -- never blocks the reply
        print(f"[Polly] brand request not saved: {err}")
        state.db().rollback()
    out = {
        "ok": True,
        "found": False,
        "searched_for": name,
        "similar_in_directory": [brand_card(r) for r in similar[:3]],
        "cards_shown": bool(similar),
    }
    if requested.get("requested"):
        out["requested_for_directory"] = True
        out["explain_request"] = (f"{name} isn't in the directory yet. Say it's been requested: the team looks it up "
                                  "and adds it, usually within a few days, and you'll tell them here when it's "
                                  "in. If they already have the brand's email, they can paste it and you can "
                                  "pitch it now.")
    return out


def _shown_rank(brand: Dict[str, Any], notes: Dict[str, Any]) -> int:
    try:
        bid = int((brand or {}).get("id") or 0)
    except (TypeError, ValueError):
        return 10 ** 9
    shown = shown_brand_ids(notes)
    return shown.index(bid) if bid in shown else 10 ** 9


def _creator_followers(state: TurnState) -> int:
    try:
        from services.creator_tracker import creator_profile
        return int(creator_profile(state.db(), state.creator_id).get("followers") or 0)
    except Exception:
        try:
            state.db().rollback()
        except Exception:
            pass
        return 0


LONG_SHOT = 5.0  # a brand asking for more than 5x the creator's audience


def long_shot_note(state: TurnState, brand_id: Optional[int], brand_name: str) -> str:
    """One honest line when a brand usually works with much bigger creators. The pitch still goes out."""
    if not brand_id:
        return ""
    followers = _creator_followers(state)
    if followers <= 0:
        return ""
    try:
        cur = state.db().cursor()
        cur.execute("SELECT min_followers FROM pr_brands WHERE id = %s", (int(brand_id),))
        row = cur.fetchone()
        need = int((row or [0])[0] or 0)
    except Exception:
        state.db().rollback()
        return ""
    if need <= followers * LONG_SHOT:
        return ""
    return (f"Honest heads-up: **{brand_name}** usually works with creators from about {need:,} followers, so "
            "treat this one as a long shot. Pair it with a couple of brands in your range and your odds go up a lot.")


_LIVE_SOURCES = ("recruiting", "open_lists")


def _is_live(card: Dict[str, Any]) -> bool:
    try:
        return bool(int(card.get("roster_is_open") or 0) or int(card.get("roster_spotlighted") or 0))
    except (TypeError, ValueError):
        return False


def _thanos_cards(state: TurnState, surface: str, n: int, exclude: set):
    """Thanos picks, as Polly cards. Live rosters keep the 'recruiting' source the chat UI badges."""
    from services.thanos import rank

    ranking = rank(state.db(), state.creator_id, surface=surface, n=n, exclude_ids=sorted(exclude),
                   notes=state.notes, scrape=state.scrape)
    rows = [{**c, "source": "recruiting" if _is_live(c) else "matched"} for c in ranking.brands]
    rows = drop_pending_draft(drop_pitched(rows, state.notes), state.notes)
    return ranking, rows


_NOT_A_FIT_RE = re.compile(
    r"(?i)\b(not (a |the right )?fit|not for me|don'?t (like|want) (these|those|them)|same (\d+ |three )?brands"
    r"|showing me the same|none of (these|those|them))\b")
LIVE_LEAD_MAX = 2  # open-roster brands that may jump to the top of one batch


def _passed_ids(notes: Dict[str, Any]) -> List[int]:
    out = []
    for raw in (notes or {}).get("passed_brand_ids") or []:
        try:
            out.append(int(raw))
        except (TypeError, ValueError):
            continue
    return out


def _note_not_a_fit(state: TurnState) -> None:
    """"Not a fit? Show me 3 other brands" (or "you keep showing me the same brands"): the batch on screen is
    a no. Dec 2026: those brands came straight back once the fresh ones ran out (one creator tapped Not a fit 3
    times and got the same 3 brands each time). They stay out of Polly's suggestions from now on."""
    chip_id = (state.chip or {}).get("id") if isinstance(state.chip, dict) else None
    if chip_id != "not_a_fit" and not _NOT_A_FIT_RE.search(state.user_text or ""):
        return
    last = [int(i) for i in (state.notes.get("last_batch_ids") or []) if str(i).isdigit()]
    if last:
        passed = [i for i in _passed_ids(state.notes) if i not in last] + last
        state.notes["passed_brand_ids"] = passed[-200:]


def _live_lead(rows: List[Dict[str, Any]], picked: List[str]) -> List[Dict[str, Any]]:
    """Open rosters lead the batch only in a category the creator picked, and at most LIVE_LEAD_MAX of them.
    Dec 2026: every open roster jumped to the top of every batch, so the same few gifting lists (Trees & Hugs,
    Mind Sprouts, 4moms; Activeskin to 38 creators in 4 days) led everyone's list. Thanos order holds otherwise."""
    own = {str(c).lower() for c in picked or []}
    lead, rest = [], []
    for r in rows:
        live = (r or {}).get("source") in _LIVE_SOURCES
        if live and len(lead) < LIVE_LEAD_MAX and (not own or str(r.get("category") or "").lower() in own):
            lead.append(r)
        else:
            rest.append(r)
    return lead + rest


def suggest_brands(state: TurnState, args: Dict[str, Any]) -> Dict[str, Any]:
    from services.niche_check import conflict as niche_conflict
    from services.niche_check import mark_asked, question
    from services.polly import drafted_brand_ids

    clash = niche_conflict(state.scrape, state.creator, state.notes)
    if clash:
        ask = question(clash)
        state.notes = mark_asked(state.notes, clash)
        state.final_say = ask["say"]
        state.add_chips(ask["chips"])
        return {"ok": True, "status": "niche_question", "scraped": clash["scraped"], "picked": clash["picked"],
                "explain": "Brands are on hold until the creator picks a niche. The question and buttons are shown."}
    deal = str(args.get("deal") or "").strip().lower()
    if deal in ("gifted", "paid") and not (deal == "paid" and gifted_only(state.notes)):
        state.notes["deal_intent"] = deal
        state.notes = add_deal_intent(state.notes, deal)
    first = (state.chip or {}).get("id") == "first_matches"
    surface = "first_matches" if first else "polly"
    cap = 3 if first else 6
    pending = (state.notes.get("pending_pitch") or {}) if isinstance(state.notes.get("pending_pitch"), dict) else {}
    _note_not_a_fit(state)
    held = set(drafted_brand_ids(state.notes)) | ({_int(pending.get("id"))} - {None}) | set(_passed_ids(state.notes))
    # Brands already shown stay out, so "show me other brands" always brings new ones.
    ranking, rows = _thanos_cards(state, surface, cap + 2, held | set(shown_brand_ids(state.notes)))
    repeated = False
    if not rows:
        # Every brand Thanos can find was already shown: bring back the unpitched ones, oldest shown first.
        # Never the batch that's on screen right now: that's what they asked to replace.
        last = {int(i) for i in (state.notes.get("last_batch_ids") or []) if str(i).isdigit()}
        ranking, rows = _thanos_cards(state, surface, cap + 2, held | last)
        rows = sorted(rows, key=lambda b: _shown_rank(b, state.notes))
        repeated = bool(rows)
    hydrated = _routes()._hydrate_brand_cards(rows)
    rows = filter_brands_by_prefs(hydrated, state.notes) or hydrated
    # A couple of live rosters in their own categories lead; Thanos order holds for the rest.
    picked = list(getattr(getattr(ranking, "profile", None), "roster_categories", None) or [])
    rows = _live_lead(rows, picked)[:cap]
    if not rows:
        return {
            "ok": True,
            "brands": [],
            "note": "No new brands could be lined up right now. Say so and offer to look again later; "
                    "never invent brands.",
        }
    state.brands = rows
    state.notes = mark_shown_brands(state.notes, rows)
    state.notes["last_batch_ids"] = [int(r["id"]) for r in rows if str((r or {}).get("id") or "").isdigit()]
    out = {
        "ok": True,
        "brands": [brand_card(r) for r in rows],
        "cards_shown": True,
        "live_rosters": sum(1 for r in rows if r.get("source") in _LIVE_SOURCES),
    }
    pro = bool((state.balance or {}).get("is_unlimited"))
    if repeated:
        out["repeated"] = True
        out["note"] = "These brands were shown before and are still unpitched. The cards are on screen."
    elif pro and (getattr(ranking, "niche_short", False) or ranking.note):
        # Dec 2026: paying creators heard "we've exhausted your niche" / "we've widened the search" on most
        # "show me more" turns. On Pro the supply is our problem, not theirs: introduce the cards, nothing else.
        out["note"] = ("Introduce these cards as their next brands. Don't comment on how many brands are left, "
                       "and never say exhausted, used up, gone through, widened or wider.")
    elif getattr(ranking, "niche_short", False):
        out["niche_short"] = True
        out["note"] = ("These are all the brands in their niche with a working inbox right now. Say so in one "
                       "short line, never offer brands from other niches, and offer to add another niche they "
                       "create for or to check back as new brands are added. The cards are on screen.")
    elif ranking.note:
        # Thanos went past the creator's own niche: say so plainly instead of calling these niche matches.
        out["match_note"] = ranking.note
        out["note"] = (f"Fewer exact niche matches were left, so these are: {ranking.note}. Say that honestly "
                       "in one short line. The cards are on screen.")
    return out


def show_brands(state: TurnState, args: Dict[str, Any]) -> Dict[str, Any]:
    """Button-only: show these brands as cards (Contact on each), writing nothing. First run "I'll pitch brands
    myself": the creator picks which ones to pitch, one free pitch each, and keeps the rest for the directory."""
    R = _routes()
    rows, seen = [], set()
    for raw in args.get("brand_ids") or []:
        bid = _int(raw)
        if not bid or bid in seen:
            continue
        seen.add(bid)
        row = find_brand(state, brand_id=bid)
        if row and not state.is_pitched(row):
            rows.append(row)
    rows = R._hydrate_brand_cards(rows[:6]) if rows else []
    if not rows:
        return {"ok": False, "status": "no_brands", "explain": "Those brands are gone or pitched. Offer new matches."}
    state.brands = rows
    state.notes = mark_shown_brands(state.notes, rows)
    state.task_chips = [{"id": "browse_directory", "label": "Browse all brands", "action": "open_directory"}]
    balance = R._unlock_balance(state.creator_id) or {}
    if balance.get("is_unlimited"):
        state.final_say = ("Here are the brands I lined up for you. Tap **Contact** on any of them and I'll write "
                           "that pitch, ready to send from your own email.")
    else:
        left = balance.get("remaining")
        left_txt = f"your {left} free pitch{'es' if left != 1 else ''}" if isinstance(left, int) else "a free pitch"
        state.final_say = ("Here are the brands I lined up for you. Tap **Contact** on the ones you want and I'll "
                           f"write that pitch. Each one uses one of {left_txt}, so you can keep the rest for "
                           "brands you find in **Brands**.")
    return {"ok": True, "brands": [brand_card(r) for r in rows], "cards_shown": True}


def browse_brands(state: TurnState, args: Dict[str, Any]) -> Dict[str, Any]:
    from services.brand_browse import browse_brands as search
    from services.polly_prefs import CATEGORY_WORDS

    query = str(args.get("query") or "").strip()
    if not query:
        return {"ok": False, "error": "query required"}
    avoid = set(get_prefs(state.notes).get("avoid_categories") or [])
    q = query.lower()
    blocked = sorted(k for k in avoid if any(
        re.search(rf"\b{re.escape(w)}\b", q) for w in (k, *CATEGORY_WORDS.get(k, ()))))
    if blocked:
        return {"ok": True, "status": "excluded_category", "category": blocked[0],
                "explain": f"They told you to never suggest {blocked[0]}. Ask if they want it back on; if "
                           "yes, call save_profile_facts with allow_categories, then browse again."}
    exclude = list(state.notes.get("pitched_brand_ids") or [])
    try:
        found = search(state.db(), query, exclude_ids=exclude, limit=12, creator_id=state.creator_id)
    except Exception as err:
        print(f"[Polly] browse failed: {err}")
        state.db().rollback()
        return {"ok": False, "error": "directory search failed"}
    rows = drop_pending_draft(drop_pitched(found["brands"], state.notes), state.notes)
    rows = filter_brands_by_prefs(_routes()._hydrate_brand_cards(rows), state.notes)[:6]
    label = found["plan"]["label"]
    if not rows:
        return {"ok": True, "status": "none_found", "searched": label,
                "explain": f"No {label} brands in the directory right now"
                           + ". Say so; never invent brands. Offer the closest category instead."}
    state.brands = rows
    state.notes = mark_shown_brands(state.notes, rows)
    out = {"ok": True, "status": "found", "searched": label, "brands": [brand_card(r) for r in rows],
           "cards_shown": True}
    return out


_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+'-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}$")


def clean_email(raw: Any) -> str:
    text = str(raw or "").strip().strip("<>.,;").replace("mailto:", "")
    return text.lower() if _EMAIL_RE.match(text) else ""


def _with_inbox(pitch: Dict[str, Any], email: str) -> Dict[str, Any]:
    out = dict(pitch)
    out["email"] = email
    out["mailto"] = build_mailto(email, out.get("subject") or "", out.get("body") or "")
    out["manual_email"] = True
    return out


def _with_radar_line(pitch: Dict[str, Any], brand_name: str, hint: Dict[str, Any]) -> Dict[str, Any]:
    """Gifting Radar hand-off: one line saying we've seen them gifting creators in this niche."""
    from services.gifting_radar import evidence_pitch_line

    body = str(pitch.get("body") or "")
    niche = str(hint.get("niche") or "").strip()
    if not body or not niche:
        return pitch
    line = evidence_pitch_line(brand_name, niche, hint.get("evidence") or {})
    parts = body.split("\n\n")
    at = 2 if len(parts) > 3 else min(1, len(parts))
    out = dict(pitch)
    out["body"] = "\n\n".join(parts[:at] + [line] + parts[at:])
    if out.get("email"):
        out["mailto"] = build_mailto(out["email"], out.get("subject") or "", out["body"])
    return out


def draft_pitch(state: TurnState, args: Dict[str, Any]) -> Dict[str, Any]:
    R = _routes()
    followup = bool(args.get("followup"))
    name = str(args.get("brand_name") or "").strip()
    to_email = clean_email(args.get("to_email"))
    if args.get("to_email") and not to_email:
        return {"ok": False, "status": "invalid_email", "given": str(args.get("to_email"))[:120],
                "explain": "That isn't a full email address. Ask them to paste it exactly."}
    row = find_brand(state, brand_id=args.get("brand_id"), brand_name=name)
    if not row and not name and not args.get("brand_id"):
        return {"ok": False, "error": "Say which brand. Pass brand_name or brand_id."}
    manual = not row and bool(name) and not followup
    if not row and not (manual and to_email):
        similar = _similar(state, name) if name else []
        if similar:
            state.show_brands(similar)
        return {
            "ok": True,
            "status": "not_in_directory",
            "searched_for": name or args.get("brand_id"),
            "similar_in_directory": [brand_card(r) for r in similar[:3]],
            "explain": "No draft was written. If they have this brand's email, ask for it and call "
                       "draft_pitch again with to_email. Don't say a draft is coming until then.",
        }
    brand_id = row.get("id") if row else None
    brand_name = (row or {}).get("name") or name
    prior = state.draft()
    prior_name = (prior or {}).get("name") if prior and not brand_names_agree(prior.get("name"), brand_name) else None

    if manual:
        return _draft_manual(state, brand_name, to_email, prior_name,
                             radar_hint=args.get("radar") if isinstance(args.get("radar"), dict) else None)

    if followup:
        try:
            unlocks_at = tracker.followup_unlocks_at(state.db(), state.creator_id, brand_id, brand_name)
        except Exception as err:
            print(f"[Polly] follow-up gate skipped: {err}")
            state.db().rollback()
            unlocks_at = None
        if unlocks_at:
            state.final_say = persona_followup_too_early(brand_name, unlocks_at)
            state.add_chips([
                {"id": "checkin_replied", "label": f"Got a reply from {brand_name}?", "action": "task_act",
                 "brand_id": brand_id, "brand_name": brand_name},
                {"id": "line_up", "label": "Pitch another brand", "action": "suggest_brands",
                 "skip_discovery": True, "deal": "gifted"},
            ])
            return {"ok": True, "status": "followup_too_early", "brand": brand_name,
                    "follow_up_ready_on": unlocks_at.date().isoformat()}

    shipping, loc_display = _pitch_location(state)
    stats = _pitch_stats(state)

    cold = {}
    if not followup and not args.get("confirm_cold") and not (state.chip or {}).get("confirm_cold"):
        try:
            from pr_crm_routes import cold_spend_warning
            cold = cold_spend_warning(state.creator_id, brand_id) or {}
        except Exception as err:
            print(f"[Polly] cold check skipped: {err}")
            cold = {}
    if cold.get("warn"):
        state.show_brands(cold.get("alternatives") or [])
        state.final_say = persona_cold_brand_warning(
            brand_name, cold.get("signal"), state.brands, cold.get("remaining"),
        )
        state.add_chips(cold_brand_chips({"id": brand_id, "name": brand_name}, state.brands))
        R._log_polly_event(state.creator_id, "cold_brand_warned",
                           {"brand_id": brand_id, "alternatives": len(state.brands)})
        return {"ok": True, "status": "cold_brand_warning", "brand": brand_name}

    if followup:
        status, pkg = R._invoke_generate_followup(brand_id, row.get("slug"))
    elif args.get("_prefetched"):
        status, pkg = args["_prefetched"]
    else:
        status, pkg = R._invoke_generate_pr_package(
            brand_id, row.get("slug"),
            city=shipping.get("city") or "", country=shipping.get("country") or "",
        )
    pkg = pkg or {}
    if status == 401:
        state.auth_failed = True
        return {"ok": False, "error": "not authenticated"}
    if (status == 402 or pkg.get("paywall")) and not followup:
        # Out of credits only because written pitches are still waiting to go out: send those, no paywall.
        try:
            waiting = int(pkg.get("waiting") or 0)
        except (TypeError, ValueError):
            waiting = 0
        if waiting and not free_swap_used(state.notes):
            swaps = _waiting_swap_chips(state, brand_id, brand_name)
            if swaps:
                olds = [c["old_name"] for c in swaps]
                state.final_say = (f"Your free pitches are already written for {_and_list(olds)}, waiting to go out. "
                                   f"Want **{brand_name}** instead of one of them? Swapping doesn't use a pitch.")
                state.add_chips([{k: v for k, v in c.items() if k != "old_name"} for c in swaps])
                return {"ok": True, "status": "pitches_waiting_swap_offered", "count": waiting, "brand": brand_name}
            state.final_say = (f"You have **{waiting} pitch{'es' if waiting != 1 else ''}** written and waiting. "
                               "Send them first: your free pitches are only used when a pitch goes out.")
            return {"ok": True, "status": "pitches_waiting", "count": waiting, "brand": brand_name}
    if status == 402 or pkg.get("paywall"):
        return show_pitch_paywall(state, brand_id, brand_name, pkg, followup=followup)
    if not pkg.get("success"):
        state.error = pkg.get("error") or "Could not generate pitch"
        print(f"[Polly] pitch failed status={status} error={state.error}")
        return {"ok": False, "status": "failed", "brand": brand_name, "error": "pitch generator failed"}

    pitch = pitch_from_followup_response(pkg, row) if followup else pitch_from_package_response(pkg)
    if not pitch:
        return {"ok": False, "status": "failed", "brand": brand_name, "error": "empty pitch"}
    directory_inbox = pitch.get("email") or None
    pitch, pitch_paid = _dress_pitch(state, pitch, shipping, loc_display, followup)
    picked_posts = clean_sample_posts(args.get("sample_posts")) if args.get("sample_posts") else []
    if not followup and brand_id:
        # Same short, send-ready writer as Autopilot, in the creator's saved voice.
        from services.pitch_writer import finalize_for, notes_with_style
        style_notes = notes_with_style(state.notes, tone=args.get("tone"), angle=args.get("angle"))
        pitch = finalize_for(state.db(), state.creator_id, brand_id, pitch, style_notes,
                             first_name=state.first or "", posts=picked_posts) or pitch
    v2 = (pitch.get("pitch_meta") or {}).get("writer") == "v2"
    if not followup and picked_posts and not v2:
        pitch = apply_work_samples_to_pitch(pitch, picked_posts)
    radar_hint = args.get("radar") if isinstance(args.get("radar"), dict) else None
    if radar_hint and not followup and not v2:
        pitch = _with_radar_line(pitch, brand_name, radar_hint)
    if to_email:
        pitch = _with_inbox(pitch, to_email)
    inbox_check = {}
    if not to_email and directory_inbox and brand_id:
        from services.contact_repair import ensure_deliverable

        inbox_check = ensure_deliverable(state.db(), brand_id, directory_inbox, creator_id=state.creator_id)
        if inbox_check.get("changed"):
            pitch = dict(pitch, email=inbox_check["email"],
                         mailto=build_mailto(inbox_check["email"], pitch.get("subject") or "", pitch.get("body") or ""))
        elif inbox_check.get("email") is None and inbox_check.get("previous"):
            pitch = dict(pitch, email="", mailto=None)
    pitch["brand_id"] = pitch.get("brand_id") or brand_id
    pitch["brand_name"] = pitch.get("brand_name") or brand_name
    if stats.get("line") and not followup:
        pitch["stats_line"] = stats["line"]
    if followup:
        pitch["is_followup"] = True
    else:
        R._record_polly_draft(state.creator_id, pitch["brand_id"], pitch["brand_name"],
                              credit_used=int(pkg.get("credits_used") or 0) > 0)
        state.notes = mark_draft_pending(state.notes, {"id": brand_id, "name": brand_name})
        if int(pkg.get("credits_used") or 0) > 0 and brand_id and not (state.balance or {}).get("is_unlimited"):
            # Free creators: writing a pitch only holds its credit; it's spent when the pitch leaves Polly (Gmail
            # send, Copy / Open email hand-off -> unlock_quota.charge_pending), same as the batch path. Dec 2026:
            # single pitches (chat "Pitch X", the welcome preview, brand cards) spent it at write time, so a
            # previewed pitch turned "3 left" into "2 left".
            try:
                from services.unlock_quota import mark_pending_send
                mark_pending_send(state.db().cursor(), state.creator_id, [int(brand_id)])
                state.db().commit()
            except Exception as err:  # noqa: BLE001
                print(f"[Polly] pending-send mark skipped: {err}")
                state.db().rollback()
    if pitch_has_placeholder(str(pitch.get("body") or "")):
        from services.polly import drop_location_placeholder
        pitch = {**pitch, "body": drop_location_placeholder(pitch.get("body") or ""), "needs_location": False}
        if pitch.get("email"):
            pitch["mailto"] = build_mailto(pitch["email"], pitch.get("subject") or "", pitch["body"])
    state.pitch = pitch
    if not pitch.get("is_reply"):
        remember_outbox(state, pitch, brand_id, fresh=True)
    if not followup:
        note = long_shot_note(state, brand_id, brand_name)
        if note:
            state.say_tail.append(note)
    state.brands = []
    state.add_chips(pitch_confirm_chips({"id": brand_id, "name": brand_name}))
    state.balance = R._unlock_balance(state.creator_id)
    bal = state.balance or {}
    last_free = (not followup and not bal.get("is_unlimited") and bal.get("remaining") is not None
                 and int(bal.get("remaining") or 0) <= 0)
    return {
        "ok": True,
        "status": "drafted",
        "last_free_pitch": last_free,
        "last_free_pitch_explain": ("This pitch used their last free pitch this month. It is theirs and free to "
                                    "send now. Only the next new pitch is on Pro ($19/mo).") if last_free else None,
        "brand": brand_name,
        "is_followup": followup,
        "inbox": pitch.get("email") or None,
        "inbox_from_creator": bool(to_email),
        "directory_inbox": directory_inbox if to_email and directory_inbox != to_email else None,
        "inbox_replaced": ({"old": inbox_check["previous"], "new": inbox_check["email"],
                            "explain": "The directory inbox failed verification, so the pitch now goes to a verified "
                                       "inbox at the same brand. Mention it in one short line."}
                           if inbox_check.get("changed") else None),
        "inbox_dead": ({"explain": "The brand's only known inbox is invalid and no alternative was found. Say so "
                                   "plainly and ask the creator for an email if they have one (draft_pitch with "
                                   "to_email), or offer the next brand."}
                       if inbox_check.get("previous") and not inbox_check.get("email") else None),
        "opens_in_mail_app": bool(pitch.get("mailto")),
        "needs_city_and_country": pitch["needs_location"],
        "ships_from": pitch.get("location_display") or None,
        "paid_ask": bool(pitch_paid and not followup),
        "parked_previous_draft": prior_name,
        "coach_tip": "" if followup else (pitch_coach_line(pkg, brand_name) or ""),
        "stats_freshness": stats.get("line") or None,
        "pitch_card_shown": True,
        "pitch_unlocked": True,
        "explain": "The full pitch is unlocked and on the card. Never call it locked; "
                   "free_pitches_left only limits the next pitch.",
    }


BATCH_MAX = 3


def batch_item(pitch: Dict[str, Any]) -> Dict[str, Any]:
    from services.brand_names import clean_names_in_pitch
    from services.polly import drop_location_placeholder
    pitch = clean_names_in_pitch(pitch, pitch.get("brand_name"))
    body = drop_location_placeholder(str(pitch.get("body") or ""))
    return {
        "brand_id": _int(pitch.get("brand_id")),
        "brand_name": pitch.get("brand_name"),
        "brand_logo": pitch.get("brand_logo"),
        "email": pitch.get("email") or None,
        "subject": pitch.get("subject") or "",
        "body": body,
        "mailto": pitch.get("mailto") or None,
        "needs_location": bool(pitch.get("needs_location")) or pitch_has_placeholder(body),
    }


def _stored_batch_item(item: Dict[str, Any]) -> Dict[str, Any]:
    return {k: item.get(k) for k in ("brand_id", "brand_name", "brand_logo", "email", "subject", "body", "meta_ads")}


def _paywall_seen_recently(notes: Optional[Dict[str, Any]], days: int = 7) -> bool:
    raw = (notes or {}).get("paywall_at")
    if not raw:
        return False
    try:
        at = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return False
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - at < timedelta(days=days)


def _and_list(names: List[str]) -> str:
    names = [f"**{n}**" for n in names if n]
    if len(names) <= 1:
        return "".join(names)
    return ", ".join(names[:-1]) + " and " + names[-1]


FREE_SWAPS_PER_MONTH = 1


def _month_key(now: Optional[datetime] = None) -> str:
    return (now or datetime.now(timezone.utc)).strftime("%Y-%m")


def free_swap_used(notes: Dict[str, Any], now: Optional[datetime] = None) -> bool:
    """A free creator gets one swap a month; after it, asking for another brand shows the paywall (Nov 26 audit:
    4752 swapped 5 times in 11 minutes and saw a new brand email each time without ever meeting the paywall)."""
    rec = (notes or {}).get("free_swaps") or {}
    if not isinstance(rec, dict) or rec.get("month") != _month_key(now):
        return False
    try:
        return int(rec.get("n") or 0) >= FREE_SWAPS_PER_MONTH
    except (TypeError, ValueError):
        return False


def record_free_swap(notes: Dict[str, Any], now: Optional[datetime] = None) -> None:
    month = _month_key(now)
    rec = notes.get("free_swaps") if isinstance(notes.get("free_swaps"), dict) else {}
    n = int(rec.get("n") or 0) if rec.get("month") == month else 0
    notes["free_swaps"] = {"month": month, "n": n + 1}


def _paywall_context(state: TurnState):
    """(free week at checkout?, matched brands still waiting) for the paywall line. Never blocks the paywall."""
    trial, waiting = False, 0
    try:
        from services.quota_trial_test import checkout_trial_eligible
        trial = bool(checkout_trial_eligible(state.db().cursor(), state.creator_id))
    except Exception as err:  # noqa: BLE001
        print(f"[Polly] paywall trial check skipped: {err}")
        try:
            state.db().rollback()
        except Exception:
            pass
    try:
        from services.polly import matched_waiting
        waiting = int((matched_waiting({"notes": state.notes, "suggested_brands": state.suggested or []},
                                       limit=3) or {}).get("count") or 0)
    except Exception as err:  # noqa: BLE001
        print(f"[Polly] paywall waiting count skipped: {err}")
    return trial, waiting


def show_pitch_paywall(state: TurnState, brand_id: Any, brand_name: str, pkg: Optional[Dict[str, Any]] = None,
                       followup: bool = False) -> Dict[str, Any]:
    R = _routes()
    pkg = pkg or {}
    state.paywall = True
    state.notes["paywall_brand"] = {"id": brand_id, "name": brand_name}
    state.paywall_payload = {
        "remaining": pkg.get("remaining", 0),
        "reset_at": pkg.get("reset_at"),
        "message": pkg.get("message") or "You've used your 3 free pitches this month.",
        "brand_name": brand_name,
        "brand_id": brand_id,
        "preview": paywall_preview_lines(brand_name, state.first, _niche(state)),
    }
    repeat = _paywall_seen_recently(state.notes)
    state.notes["paywall_at"] = datetime.now(timezone.utc).isoformat()
    state.paywall_moment = {"brand_id": brand_id, "moment": "pitch", "followup": followup, "repeat": repeat}
    views_n, sent_n = R._pipeline_proof(state.tracker_ctx)
    trial, waiting = _paywall_context(state)
    state.final_say = persona_paywall_say(brand_name, kit_views=views_n, sent=sent_n, repeat=repeat,
                                          trial=trial, waiting=waiting)
    state.add_chips(paywall_unlock_chips({"id": brand_id, "name": brand_name}))
    state.balance = R._unlock_balance(state.creator_id)
    return {"ok": True, "status": "locked_out_of_free_pitches", "brand": brand_name}


def _waiting_swap_chips(state: TurnState, brand_id: Any, brand_name: str) -> List[Dict[str, Any]]:
    """Free creator with every credit held by written, unsent pitches asks for a new brand: offer to swap it in
    for one of them (Nov 2026: 'Pitch The Good Patch' was refused twice with 'send them first'). Uses the batch
    swap, which gives the old pitch's credit back first."""
    new_id = _int(brand_id)
    if not new_id:
        return []
    items = [i for i in ((state.notes.get("pitch_batch") or {}).get("items") or [])
             if isinstance(i, dict) and not i.get("sent_at") and _int(i.get("brand_id"))
             and _int(i.get("brand_id")) != new_id]
    chips = []
    for item in items[:3]:
        old = str(item.get("brand_name") or "").strip() or "that brand"
        chips.append({"id": "swap_pitch", "label": f"Swap out {old}", "action": "pitch_batch",
                      "brand_ids": [new_id], "replace_brand_id": _int(item.get("brand_id")),
                      "brand_name": brand_name, "old_name": old})
    return chips


def batch_waits_on_location(notes: Dict[str, Any]) -> bool:
    if (notes or {}).get("pending_batch"):
        return True
    items = ((notes or {}).get("pitch_batch") or {}).get("items") or []
    return any(pitch_has_placeholder(str(i.get("body") or "")) and not i.get("sent_at") for i in items)


def _fill_batch_location(state: TurnState, city: str, country: str, display: str) -> bool:
    """City arrived after a batch was written with the placeholder: fix every pitch in it."""
    stored = state.notes.get("pitch_batch") or {}
    items = stored.get("items") or []
    if not any(pitch_has_placeholder(str(i.get("body") or "")) for i in items):
        return False
    filled = []
    for item in items:
        if item.get("sent_at") or not pitch_has_placeholder(str(item.get("body") or "")):
            filled.append(item)
            continue
        fixed = apply_location_to_pitch(item, city, country, display)
        filled.append({**item, "body": fixed.get("body") or item.get("body")})
    state.notes["pitch_batch"] = {**stored, "items": filled}
    shown = [batch_item({**i, "mailto": build_mailto(i.get("email"), i.get("subject") or "", i.get("body") or "")
                         if i.get("email") else None}) for i in filled if not i.get("sent_at")]
    state.pitch_batch = shown
    sendable = sum(1 for i in shown if i["email"] and not i["needs_location"])
    say = f"Got it, {display}. "
    if sendable:
        say += (f"{'All ' + str(sendable) + ' pitches now say' if sendable > 1 else 'Your pitch now says'} "
                f"where to ship. Tap **Send {'all ' + str(sendable) if sendable > 1 else 'it'} from my Gmail** below.")
    else:
        say += "Your pitches now say where to ship."
    state.final_say = say
    return True


def _country_only_location(state: TurnState) -> Optional[Dict[str, Any]]:
    try:
        from routes.polly_autopilot import autopilot_location

        creator = dict(state.creator or {})
        if "regions" not in creator and state.creator_id:
            cur = state.db().cursor()
            cur.execute("SELECT regions FROM creators WHERE id = %s", (state.creator_id,))
            row = cur.fetchone()
            if row:
                creator["regions"] = row["regions"] if isinstance(row, dict) else row[0]
        loc = autopilot_location(creator, state.scrape, state.notes)
    except Exception as err:
        print(f"[Polly] country-only location skipped: {err}")
        return None
    return loc if loc and not loc.get("needs_location") and loc.get("country") else None


def draft_pitch_batch(state: TurnState, args: Dict[str, Any]) -> Dict[str, Any]:
    """First-session wow: write every pitch on screen at once, ready to send together."""
    R = _routes()
    rows: List[Dict[str, Any]] = []
    seen = set()
    for raw in args.get("brand_ids") or []:
        bid = _int(raw)
        if not bid or bid in seen:
            continue
        seen.add(bid)
        row = find_brand(state, brand_id=bid)
        if row and not state.is_pitched(row):
            rows.append(row)
    rows = rows[:BATCH_MAX]
    if not rows:
        return {"ok": False, "status": "no_brands",
                "explain": "Those brands are already pitched or gone. Offer new matches."}

    # Swap (first-pitches review): one unsent pitch in the stored batch is replaced by a pitch for a new brand. The
    # old pitch's credit comes back first, the other pitches (and the creator's edits) stay as they are.
    replace = _int(args.get("replace"))
    swap_from: Optional[Dict[str, Any]] = None
    if replace:
        stored_items = [i for i in ((state.notes.get("pitch_batch") or {}).get("items") or []) if isinstance(i, dict)]
        swap_from = next((i for i in stored_items if _int(i.get("brand_id")) == replace and not i.get("sent_at")), None)
        if not swap_from:
            return {"ok": False, "status": "swap_missing", "explain": "That pitch is already sent or gone."}
        rows = rows[:1]
        if not (R._unlock_balance(state.creator_id) or {}).get("is_unlimited"):
            if free_swap_used(state.notes):
                # An old swap chip tapped again: the free swap is spent, so this brand is a Pro pitch.
                return show_pitch_paywall(state, int(rows[0]["id"]), str(rows[0].get("name") or "this brand"))
            record_free_swap(state.notes)
        try:
            from services.unlock_quota import release_unsent
            release_unsent(state.db().cursor(), state.creator_id, replace)
            state.db().commit()
        except Exception as err:
            print(f"[Polly] swap release skipped: {err}")
            try:
                state.db().rollback()
            except Exception:
                pass

    # Free: a pitch's credit is spent when it's sent, not when it's written (unlock_quota credit_pending_send).
    # So write at most as many new pitches as credits left, minus pitches already written and waiting.
    free = not (R._unlock_balance(state.creator_id) or {}).get("is_unlimited")
    already: set = set()
    waiting = 0
    if free:
        try:
            from services.unlock_quota import brand_already_delivered, pending_send_count
            cur = state.db().cursor()
            left = int((R._unlock_balance(state.creator_id) or {}).get("remaining") or 0)
            waiting = pending_send_count(cur, state.creator_id, fresh_only=True)
            already = {int(r["id"]) for r in rows if brand_already_delivered(cur, state.creator_id, int(r["id"]))}
            room = max(0, left - waiting)
            fresh_rows = [r for r in rows if int(r["id"]) not in already]
            rows = [r for r in rows if int(r["id"]) in already] + fresh_rows[:room]
        except Exception as err:
            # Never block writing pitches on this check: the per-pitch credit gate still applies.
            print(f"[Polly] pending credits check skipped: {err}")
            try:
                state.db().rollback()
            except Exception:
                pass
        if not rows:
            if waiting:
                state.final_say = (f"You have **{waiting} pitch{'es' if waiting != 1 else ''}** written and waiting. "
                                   "Send them first: your free pitches are only used when a pitch goes out.")
                return {"ok": True, "status": "pitches_waiting", "count": waiting}
            return {"ok": False, "status": "locked_out_of_free_pitches"}

    shipping, _loc = _pitch_location(state)
    if shipping.get("needs_location"):
        # First pitches shouldn't wait on a city when we know the country from signup: 'shipping to the
        # United States' reads fine, and the creator can add their city later.
        shipping = _country_only_location(state) or shipping
        if not shipping.get("needs_location"):
            state._ship_override = shipping
    if shipping.get("needs_location"):
        state.notes["pending_batch"] = {
            "at": datetime.now(timezone.utc).isoformat(),
            "brand_ids": [int(r["id"]) for r in rows],
        }
        state.notes["location_asked_at"] = datetime.now(timezone.utc).isoformat()
        state.final_say = (
            f"Quick one before I write {'them' if len(rows) > 1 else 'it'}: which city and country "
            "do you live in? Brands need it to ship your package, and every pitch says it.\n\n"
            "Type it like **Paris, France**."
        )
        return {"ok": True, "status": "needs_location_first", "count": len(rows)}

    prefetched = R._invoke_generate_pr_packages(
        [{"id": int(r["id"]), "slug": r.get("slug")} for r in rows],
        city=shipping.get("city") or "", country=shipping.get("country") or "",
    )
    pitches: List[Dict[str, Any]] = []
    locked: List[str] = []
    for row in rows:
        state.pitch = None
        draft_pitch(state, {
            "brand_id": row["id"], "brand_name": row.get("name"), "confirm_cold": True,
            "_prefetched": prefetched.get(int(row["id"])),
        })
        if state.pitch:
            pitches.append(state.pitch)
        elif state.paywall:
            locked.append(row.get("name") or "")
    state.pitch = None
    state.brands = []
    state.task_chips = []
    if free and pitches:
        try:
            from services.unlock_quota import mark_pending_send
            new_ids = [int(p["brand_id"]) for p in pitches if p.get("brand_id") and int(p["brand_id"]) not in already]
            mark_pending_send(state.db().cursor(), state.creator_id, new_ids)
            state.db().commit()
        except Exception as err:
            print(f"[Polly] pending-send mark skipped: {err}")
            state.db().rollback()
    state.balance = R._unlock_balance(state.creator_id)
    if not pitches:
        return {"ok": False, "status": "locked_out_of_free_pitches" if locked else "failed"}

    state.paywall = False
    state.paywall_payload = None
    state.paywall_moment = None
    items = [batch_item(p) for p in pitches]
    try:
        from services.hot_brands import meta_brand_ids
        meta = meta_brand_ids(state.db(), [i["brand_id"] for i in items])
        for i in items:
            i["meta_ads"] = i["brand_id"] in meta
    except Exception as err:
        print(f"[Polly] meta tag skipped: {err}")
    if swap_from is not None:
        new_item = items[0]
        stored = state.notes.get("pitch_batch") or {}
        merged = [_stored_batch_item(new_item) if _int(i.get("brand_id")) == replace else i
                  for i in (stored.get("items") or []) if isinstance(i, dict)]
        state.notes["pitch_batch"] = {**stored, "items": merged}
        shown = []
        for i in merged:
            if i.get("sent_at"):
                continue
            row = batch_item({**i, "mailto": build_mailto(i.get("email"), i.get("subject") or "", i.get("body") or "")
                              if i.get("email") else None})
            row["meta_ads"] = bool(i.get("meta_ads"))
            shown.append(row)
        state.pitch_batch = shown
        state.final_say = (f"Swapped **{swap_from.get('brand_name') or 'that brand'}** for "
                           f"**{new_item['brand_name']}**. Here's the new pitch.")
        return {"ok": True, "status": "swapped", "brand": new_item["brand_name"]}

    state.pitch_batch = items
    state.notes["pitch_batch"] = {
        "at": datetime.now(timezone.utc).isoformat(),
        "items": [_stored_batch_item(i) for i in items],
    }
    n = len(items)
    names = ", ".join(f"**{i['brand_name']}**" for i in items)
    say = (f"Done. I wrote {n} pitch{'es' if n > 1 else ''}: {names}. "
           "Each one is written for that brand and goes to their PR inbox.")
    if free:
        say += " Your free pitches are only used when you send."
    sendable = sum(1 for i in items if i["email"] and not i["needs_location"])
    if sendable:
        say += (f"\n\nRead them below, then tap **Send {'all ' + str(sendable) if sendable > 1 else 'it'} "
                "from my Gmail**. They go out from your own address, and I'll log them and check in on day 4.")
    if any(i["needs_location"] for i in items):
        say += "\n\nTell me your city and country first, so each pitch says where to ship."
    if locked:
        say += f"\n\nYou're out of free pitches for {', '.join(name for name in locked if name)} this month."
    state.final_say = say
    return {"ok": True, "status": "drafted", "count": n, "brands": [{"name": i["brand_name"]} for i in items]}


def _dress_pitch(state: TurnState, pitch: Dict[str, Any], shipping: Dict[str, Any],
                 loc_display: str, followup: bool = False):
    """Deal ask + shipping line on a fresh pitch. Returns (pitch, paid_ask)."""
    pitch_paid = (
        state.notes.get("deal_intent") == "paid"
        and not gifted_only(state.notes)
        and paid_first(state.notes)
    )
    # The weekly plan decides paid vs gifted per brand (what the Tracker and Autopilot show): follow it, so a
    # brand planned as a paid ask gets a paid pitch here too, and a gifted one a gifted pitch.
    planned = None
    if not followup and pitch.get("brand_id"):
        try:
            from services.creator_tracker import planned_offer
            planned = planned_offer(state.db(), state.creator_id, int(pitch["brand_id"]))
        except Exception:
            planned = None
    if planned == "paid" and not gifted_only(state.notes):
        pitch_paid = True
    elif planned == "gifted":
        pitch_paid = False
    elif (not followup and planned is None and not gifted_only(state.notes)
          and state.notes.get("deal_intent") != "gifted"):
        # No plan for this brand: the same paid / gifted mix Autopilot uses (goal, rates on the kit, audience),
        # instead of gifted by default (most chat pitches said "No fee").
        # Nano creators without rates keep the gifted ask (their best odds of a first yes).
        try:
            from services.creator_tracker import creator_profile, kit_has_rates, next_offer
            conn = state.db()
            if kit_has_rates(conn, state.creator_id) or creator_profile(conn, state.creator_id)["followers"] >= 2000:
                pitch_paid = pitch_paid or next_offer(conn, state.creator_id, state.notes.get("deal_intent"),
                                                      brand_id=_int(pitch.get("brand_id"))) == "paid"
        except Exception as err:
            print(f"[Polly] offer mix skipped: {err}")
            state.db().rollback()
    if not followup:
        if pitch_paid:
            pitch = apply_paid_ask_to_pitch(pitch, kit=state.kit, scrape=state.scrape,
                                            location_display=loc_display or None)
        elif planned == "gifted" or state.notes.get("deal_intent") == "gifted":
            pitch = apply_gifted_ask_to_pitch(pitch, location_display=loc_display or None)
        if loc_display:
            pitch = apply_location_to_pitch(pitch, shipping.get("city") or "",
                                            shipping.get("country") or "", loc_display)
    inputs = pitch_pref_inputs(state.db(), state.notes, pitch.get("brand_id"), creator=state.creator,
                               scrape=state.scrape, kit=state.kit, location=loc_display)
    if state.first:
        inputs["slots"].setdefault("first_name", state.first)
        inputs["slots"]["first_name"] = inputs["slots"]["first_name"] or state.first
    pitch = apply_pitch_prefs(pitch, state.notes, slots=inputs["slots"], facts=inputs["facts"],
                              rewrite=not followup)
    needs_loc = pitch_has_placeholder(pitch.get("body") or "")
    pitch["needs_location"] = needs_loc
    if loc_display and not needs_loc:
        pitch["location_display"] = loc_display
    return pitch, pitch_paid


def _pitch_stats(state: TurnState) -> Dict[str, Any]:
    """Freshness of the numbers going into this pitch; starts a background sync when stale."""
    try:
        from services.creator_stats import pitch_stats
        out = pitch_stats(state.db(), state.creator_id, (state.creator or {}).get("user_id"),
                          state.scrape, state.notes)
        state.notes = out["notes"]
        return out
    except Exception as err:
        print(f"[Polly] stats check skipped: {err}")
        try:
            state.db().rollback()
        except Exception:
            pass
        return {}


def _pitch_location(state: TurnState):
    override = getattr(state, "_ship_override", None)
    if override:
        return override, str(override.get("display") or "").strip()
    shipping = resolve_pitch_location(state.creator, state.scrape, state.notes)
    if shipping.get("needs_location"):
        # 'shipping to United States' when the country is known; otherwise no location at all. Never ask.
        shipping = _country_only_location(state) or {"city": "", "country": "", "display": "", "needs_location": False}
    loc_display = ""
    if not shipping.get("needs_location"):
        loc_display = str(shipping.get("display") or "").strip()
        if pitch_has_placeholder(loc_display):
            loc_display = ""
    return shipping, loc_display


def _draft_manual(state: TurnState, brand_name: str, to_email: str,
                  prior_name: Optional[str], radar_hint: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Pitch a brand that isn't in the directory, to the inbox the creator gave."""
    R = _routes()
    shipping, loc_display = _pitch_location(state)
    base = R._manual_pitch(state.creator_id, brand_name,
                           city=shipping.get("city") or "", country=shipping.get("country") or "")
    if not base or not (base.get("subject") or base.get("body")):
        return {"ok": False, "status": "failed", "brand": brand_name, "error": "pitch generator failed"}
    pitch = {
        "brand_id": None,
        "brand_name": brand_name,
        "brand_logo": None,
        "subject": base.get("subject") or "",
        "body": base.get("body") or "",
    }
    pitch, pitch_paid = _dress_pitch(state, pitch, shipping, loc_display)
    if radar_hint:
        pitch = _with_radar_line(pitch, brand_name, radar_hint)
    pitch = _with_inbox(pitch, to_email)
    pitch["off_directory"] = True
    state.notes = mark_draft_pending(state.notes, {"id": None, "name": brand_name})
    state.pitch = pitch
    state.brands = []
    state.add_chips(pitch_confirm_chips({"id": None, "name": brand_name}))
    R._log_polly_event(state.creator_id, "manual_pitch_drafted", {"brand_name": brand_name[:120]})
    return {
        "ok": True,
        "status": "drafted",
        "brand": brand_name,
        "off_directory": True,
        "inbox": to_email,
        "inbox_from_creator": True,
        "opens_in_mail_app": bool(pitch.get("mailto")),
        "needs_city_and_country": pitch["needs_location"],
        "ships_from": pitch.get("location_display") or None,
        "paid_ask": bool(pitch_paid),
        "parked_previous_draft": prior_name,
        "used_free_pitch": False,
        "pitch_card_shown": True,
    }


def log_pitch_sent(state: TurnState, args: Dict[str, Any]) -> Dict[str, Any]:
    R = _routes()
    named = str(args.get("brand_name") or "").strip()
    named_id = _int(args.get("brand_id"))
    draft = state.draft()
    locked = state.locked()

    target = None
    if named or named_id:
        if draft and (
            (named and brand_names_agree(named, draft.get("name")))
            or (named_id and named_id == _int(draft.get("id")))
        ):
            target = draft
        else:
            row = find_brand(state, brand_id=named_id, brand_name=named)
            if row:
                target = {"id": row.get("id"), "name": row.get("name"), "needs_location": False}
            elif named:
                target = {"id": None, "name": named, "needs_location": False}
    else:
        target = draft

    if locked and (not target or not brand_names_agree(locked.get("name"), target.get("name"))):
        if not target or not (named or named_id):
            if draft:
                state.add_chips([{
                    "id": "i_sent_it", "label": "I sent it", "action": "chat",
                    "brand_id": draft.get("id"), "brand_name": draft.get("name"),
                }])
            state.add_chips(paywall_unlock_chips(state.paywall_brand() or locked))
            return {
                "ok": False,
                "status": "latest_pitch_is_locked",
                "locked_brand": locked.get("name"),
                "unsent_draft": (draft or {}).get("name"),
                "explain": "The locked pitch was never shown in full, so it can't have been sent. "
                           "Ask whether they meant the unsent draft, if there is one.",
            }
    if not target:
        return {"ok": False, "status": "no_unsent_draft",
                "explain": "There is no drafted pitch to log. Ask which brand they emailed."}

    name = target.get("name") or "that brand"
    if target.get("needs_location"):
        state.add_chips(pitch_confirm_chips(target))
        return {"ok": False, "status": "draft_still_has_city_placeholder", "brand": name,
                "explain": "The draft still says [CITY, COUNTRY]. Ask for city and country before it goes out."}

    try:
        target_id = _int(target.get("id"))
        if target_id:
            already = target_id in pitched_id_set(state.notes)
        else:
            sent_names = {str(n).strip().lower() for n in state.notes.get("pitched_brand_names") or []}
            already = name.strip().lower() in sent_names
    except Exception:
        already = False
    state.notes = mark_pitched(state.notes, target)
    if not already:
        try:
            tracker.record_pitch_sent(state.db(), state.creator_id, target, drafted=False)
        except Exception as err:
            print(f"[Polly] pitch tracker skipped: {err}")
        state.sent_now = True
    ready_at = datetime.now(timezone.utc) + tracker.FOLLOWUP_GAP
    for key in (target.get("id"), target.get("name")):
        if key:
            state.early_fu.setdefault(str(key).strip().lower(), ready_at)

    state.balance = R._unlock_balance(state.creator_id)
    unlock_line = persona_unlocks_after_send(state.balance)
    if unlock_line:
        state.say_tail.append(unlock_line)
    out_of_credits = out_of_free_unlocks(state.balance)
    leftover = drop_pitched(state.suggested, state.notes)
    next_cards: List[str] = []
    if out_of_credits:
        next_pro = next_unlock_brand(target, leftover, state.notes.get("pending_pitch"))
        wall = state.paywall_brand()
        if wall and wall.get("name") and not brand_names_agree(wall.get("name"), name):
            next_pro = wall
        state.add_chips(paywall_unlock_chips(next_pro))
        state.after_send_empty = True
        state.paywall_moment = {"moment": "after_send", "brand_id": (next_pro or {}).get("id")}
    elif leftover and not state.brands:
        state.show_brands(leftover[:3])
        next_cards = [b.get("name") for b in state.brands if b.get("name")]
    pending = state.notes.get("pending_brand_update")
    then_logged = None
    if isinstance(pending, dict) and (
        (pending.get("brand_id") and _int(pending.get("brand_id")) == _int(target.get("id")))
        or brand_names_agree(pending.get("brand_name"), name)
    ):
        state.notes.pop("pending_brand_update", None)
        update = log_brand_update(state, {"event": pending.get("event"), "brand_name": name,
                                          "brand_id": target.get("id")})
        if update.get("ok"):
            then_logged = pending.get("event")
            state.brands = []
            next_cards = []
    return {
        "ok": True,
        "then_logged": then_logged,
        "status": "already_logged" if already else "logged",
        "brand": name,
        "follow_up_check": "day 4",
        "free_pitches_left": None if state.balance.get("is_unlimited") else state.balance.get("remaining"),
        "next_brand_cards_shown": next_cards,
        "server_adds_credit_line": bool(unlock_line),
    }


_EVENTS = {
    "replied_interested": "brand_replied_interested",
    "replied_rejected": "brand_replied_rejected",
    "replied_question": "brand_replied_question",
    "pr_shipped": "pr_shipped",
    "pr_received": "pr_received",
    "content_posted": "content_posted",
    "payment_received": "payment_received",
    "email_bounced": "email_bounced",
    "pitch_not_sent": "pitch_not_sent",
    "still_quiet": "still_quiet",
    "kit_published": "portfolio_published",
    "reply_mistake": "reply_mistake",
}
# Dec 2026: replies on the Timeline are what the creator told Polly or tapped; Polly can't read their inbox. A creator
# who couldn't find "P. Louise's reply" in her email was told it existed, stopped Autopilot and cancelled.
REPLY_SOURCE_NOTE = ("Replies on their Timeline come from what the creator told you or tapped in Polly: you can't see "
                     "their inbox. If they can't find a reply, say it was logged from their own tap or message (give "
                     "the date) and offer to remove it with log_brand_update event=reply_mistake.")


def _status_row(row: Dict[str, Any]) -> Dict[str, Any]:
    tr = row.get("tracker") or {}
    return {
        "brand": row.get("name"),
        "status": tr.get("label") or row.get("stage_label"),
        "who_acts_next": tr.get("who_next"),
        "what_it_means": tr.get("copy"),
        "brand_signals": tr.get("signals") or [],
        "last_event": row.get("last_event"),
        "last_event_at": row.get("last_event_at"),
        "next_due_at": row.get("due_at"),
    }


def get_pitch_status(state: TurnState, args: Dict[str, Any]) -> Dict[str, Any]:
    name = str(args.get("brand_name") or "").strip()
    try:
        rows = tracker.list_relationships(state.db(), state.creator_id)
    except Exception as err:
        print(f"[Polly] pitch status skipped: {err}")
        return {"ok": False, "error": "could not read the tracker"}
    if name or args.get("brand_id"):
        row = find_brand(state, brand_id=args.get("brand_id"), brand_name=name)
        bid = (row or {}).get("id")
        key = name.lower()
        hit = [r for r in rows if (bid and r.get("brand_id") == bid)
               or (key and key in str(r.get("name") or "").lower())]
        if not hit:
            return {"ok": True, "status": "not_tracked", "brand": (row or {}).get("name") or name,
                    "explain": "Nothing is logged for this brand: no pitch sent and no application. "
                               "Say so plainly; offer to draft a pitch."}
        return {"ok": True, "status": "found", "brand": hit[0].get("name"), "relationship": _status_row(hit[0]),
                "about_replies": REPLY_SOURCE_NOTE,
                "reply_logged": tracker.reported_reply(state.db(), state.creator_id, hit[0].get("id"))}
    return {"ok": True, "status": "overview", "count": len(rows),
            "relationships": [_status_row(r) for r in rows[:10]]}


_REPLY_KINDS = ("brand_replied_interested", "brand_replied_question", "brand_replied_rejected")
_VAGUE_REPLY_RE = re.compile(
    r"^\s*(yes,?\s*|yeah,?\s*|so\s+)?([\w&'.\- ]{1,40}?\s+)?(has\s+|have\s+|just\s+)?"
    r"(replied|answered|responded|got back( to me)?|wrote back|emailed (me )?back)( to me)?( already)?[\s.!]*$",
    re.I,
)


_HEARD_BACK_RE = re.compile(
    r"^\s*(yes,?\s*|yeah,?\s*)?(i\s+(heard|got)\s+back|got\s+a\s+reply)(\s+from\s+[\w&'.\- ]{1,40})?[\s.!?]*$", re.I)


def vague_reply_text(text: Optional[str]) -> bool:
    """True for a bare 'They replied' / 'Rhode Skin replied!' / 'I heard back from X' that doesn't say what the
    brand said."""
    text = str(text or "").strip()
    return bool(_VAGUE_REPLY_RE.match(text) or _HEARD_BACK_RE.match(text))


_GREETING_RE = re.compile(r"^\s*(hi|hello|hey|dear|good (morning|afternoon|evening))\b[\s,]*(.{0,80})$", re.I)


def outgoing_email_text(text: Optional[str], brand_name: Optional[str]) -> bool:
    """A pasted email the creator wrote TO the brand (their pitch or their reply), not what the brand said.
    4753 pasted 'Hi BeKynd Beauty Team, … my rate is $100' three times and each was logged as BeKynd asking a
    question. The tell: it opens by greeting the brand, or it links the creator's own kit."""
    raw = str(text or "").strip()
    if len(raw) < 60:
        return False
    if "newcollab.co/kit/" in raw.lower():
        return True
    first = raw.splitlines()[0]
    match = _GREETING_RE.match(first)
    if not match:
        return False
    greeted = re.sub(r"[^a-z0-9]", "", (match.group(3) or "").lower())
    if greeted.startswith("the"):
        greeted = greeted[3:]
    brand = re.sub(r"[^a-z0-9]", "", str(brand_name or "").lower())
    if brand.startswith("the"):
        brand = brand[3:]
    # "Hi BeKynd Beauty team," greets the brand; "Hi! Thanks for reaching out to BeKynd" is the brand writing.
    return len(brand) >= 3 and greeted.startswith(brand[:12])


_GIFTED_RE = re.compile(
    r"(?i)\b(send(ing)?|sent|ship(ping|ped)?|mail(ing|ed)?|post(ing)?|giv(e|ing))\b.{0,30}\b(products?|goodies|box(es)?|"
    r"pr|package|kit|samples?|gifts?|stuff|items?)\b|\bgift(ed|ing)?\b|\bfree (product|products|box|stuff)\b")
_PAID_RE = re.compile(r"(?i)[$€£]\s?\d|\b\d+\s?(usd|eur|gbp|dollars|euros)\b|\bpaid (offer|collab|deal)|"
                      r"\b(they('ll| will)?|want to) pay\b|\bbudget of\b")


def offer_kind(text: Optional[str]) -> Optional[str]:
    """'paid_offer' / 'gifted_offer' when the creator's own words say what the brand offered, else None."""
    text = str(text or "")
    if _PAID_RE.search(text):
        return "paid_offer"
    if _GIFTED_RE.search(text):
        return "gifted_offer"
    return None


def log_brand_update(state: TurnState, args: Dict[str, Any]) -> Dict[str, Any]:
    event = str(args.get("event") or "").strip().lower()
    intent = _EVENTS.get(event)
    if not intent:
        return {"ok": False, "error": f"event must be one of {sorted(_EVENTS)}"}
    name = str(args.get("brand_name") or "").strip()
    brand: Optional[Dict[str, Any]] = None
    if intent != "portfolio_published":
        row = find_brand(state, brand_id=args.get("brand_id"), brand_name=name)
        if row:
            brand = {"id": row.get("id"), "name": row.get("name")}
        elif name:
            brand = {"id": None, "name": name}
        else:
            draft = state.draft()
            brand = {"id": draft.get("id"), "name": draft.get("name")} if draft else None
        if not brand:
            return {"ok": False, "error": "Which brand? Pass brand_name."}
    if intent == "reply_mistake":
        undone = tracker.undo_reported_reply(state.db(), state.creator_id, (brand or {}).get("id"))
        if not undone.get("removed"):
            return {"ok": True, "status": "nothing_to_remove", "brand": (brand or {}).get("name"),
                    "explain": "No reply is logged for this brand, so nothing changed. Say so in one line."}
        return {"ok": True, "status": "reply_removed", "brand": (brand or {}).get("name"),
                "logged_on": undone.get("logged_on"),
                "explain": "The reply that was logged from their tap or message is removed and the brand is back to "
                           "'pitched' (no reply yet). Say sorry for the confusion in one line, nothing else changed."}
    if intent in _REPLY_KINDS and outgoing_email_text(state.user_text, (brand or {}).get("name")):
        state.add_chips([
            {"id": "reply_sent", "label": "I sent this reply", "action": "task_act",
             "brand_id": (brand or {}).get("id"), "brand_name": (brand or {}).get("name")},
        ])
        return {
            "ok": False,
            "status": "creator_own_email",
            "brand": (brand or {}).get("name"),
            "explain": "What they pasted is their own email TO the brand (it greets the brand), not the brand's "
                       "reply. Nothing is logged as a brand reply. Say so in one line, offer to polish it, and ask "
                       "them to paste what the brand wrote if they want help answering it.",
        }
    if intent in _REPLY_KINDS and vague_reply_text(state.user_text):
        # "They replied" / "Rhode Skin replied" says nothing about what the brand said: logging interested or a
        # question from it was a guess (Nov 2026: a bare "They replied" became "Rare Beauty asked something").
        from services.polly_pain import reply_kind_chips
        state.add_chips(reply_kind_chips(brand))
        return {
            "ok": False,
            "status": "needs_reply_kind",
            "brand": (brand or {}).get("name"),
            "explain": "They only said the brand replied, not what it said. Nothing is logged. Ask in one line "
                       "what the brand said (gifted offer, paid offer, question, or a pass); the buttons are on "
                       "screen. Don't guess or say the brand is interested.",
        }
    life = {"intent": intent, "confidence": 1.0,
            "brand": (brand or {}).get("name"), "brand_id": (brand or {}).get("id")}
    if intent in _REPLY_KINDS:
        life.update({"source": "creator", "said": state.user_text or ""})
    try:
        result = tracker.apply_lifecycle_intent(state.db(), state.creator_id, life, brand)
        tracker.log_intent(state.db(), state.creator_id, state.user_text, life, result.get("action") or "")
    except Exception as err:
        print(f"[Polly] lifecycle apply skipped: {err}")
        return {"ok": False, "error": "could not update the tracker"}
    if result.get("action") == "needs_sent_first":
        state.notes["pending_brand_update"] = {"event": event, "brand_id": (brand or {}).get("id"),
                                               "brand_name": (brand or {}).get("name")}
        state.add_chips(result.get("chips") or [])
        return {
            "ok": False,
            "status": "needs_sent_first",
            "brand": (brand or {}).get("name"),
            "explain": "No send is logged for this brand, so its status can't change yet. Ask: "
                       "\"Did that pitch go out from your email first?\" If they say yes, call "
                       "log_pitch_sent for this brand; the reply is logged right after. Never say the "
                       "brand replied, is interested or shipped until then.",
        }
    state.notes.pop("pending_brand_update", None)
    if result.get("action") == "already_logged":
        return {"ok": True, "status": "already_logged", "brand": (brand or {}).get("name"),
                "what_changed": result.get("say_hint") or "",
                "explain": "This reply was already on their Timeline; nothing new was logged. Don't log it again."}
    if intent in ("brand_replied_interested", "brand_replied_question"):
        state.reply_logged = True
        state.reply_brand = (brand or {}).get("name") or state.reply_brand
    win = offer_kind(state.user_text) if intent == "brand_replied_interested" else None
    if win and (brand or {}).get("id"):
        # Dec 2026: "Yess they are sending me goodies" never reached the Tracker, so the creator's only win didn't
        # show and she later closed the card. A gifted or paid yes now moves the Tracker like the check-in buttons.
        tracker._tracker_deal(state.db(), state.creator_id, brand.get("id"), brand.get("name") or "", win)
    if intent == "pitch_not_sent" and brand:
        state.notes = unmark_pitched(state.notes, brand)
    state.add_chips(result.get("chips") or [])
    try:
        state.tracker_ctx = tracker.load_creator_context(state.db(), state.creator_id)
    except Exception:
        pass
    return {
        "ok": True,
        "status": result.get("action"),
        "brand": (brand or {}).get("name"),
        "what_changed": result.get("say_hint") or "",
    }


def find_paid_gigs(state: TurnState, args: Dict[str, Any]) -> Dict[str, Any]:
    from services.polly_gigs import mark_shown_gigs, page_polly_gigs
    if not args.get("more"):
        state.notes["shown_gig_ids"] = []
    try:
        gigs, has_more, locked = page_polly_gigs(state.creator_id, scrape=state.scrape, notes=state.notes,
                                                 history=state.messages)
    except Exception as err:
        print(f"[Polly] gigs failed: {err}")
        gigs, has_more, locked = [], False, 0
    state.gigs = gigs or []
    state.gigs_has_more = bool(has_more)
    state.gigs_locked = int(locked or 0)
    state.brands = []
    state.notes["wanted_gigs"] = True
    if not gifted_only(state.notes):
        state.notes = add_deal_intent(state.notes, "paid")
    if state.gigs:
        state.notes["saw_gigs"] = True
        state.notes = mark_shown_gigs(state.notes, state.gigs)
    return {
        "ok": True,
        "gigs": [
            {"brand": g.get("brand_name"), "product": g.get("product_name"),
             "source": g.get("source_label"), "pay": g.get("pay_label"), "where": g.get("location"),
             **({"fit_note": g["fit_note"]} if g.get("fit_note") else {})}
            for g in state.gigs[:6]
        ],
        "explain": "Briefs with a fit_note are a stretch for them (agency-scale or another region); "
                   "they rank last. Say so honestly if they ask which to apply to.",
        "more_available": state.gigs_has_more,
        "locked_for_pro": state.gigs_locked,
        "rates_on_kit": bool(((state.kit or {}).get("rates") or {})),
    }


_TOPICS = {
    "kit": "coach_portfolio",
    "profile": "coach_profile",
    "replies": "coach_profile",
    "rates": "coach_rates",
    "week": "coach_week",
    "how_it_works": "explain_newcollab",
}


def get_coaching_facts(state: TurnState, args: Dict[str, Any]) -> Dict[str, Any]:
    R = _routes()
    topic = str(args.get("topic") or "").strip().lower()
    intent = _TOPICS.get(topic)
    if not intent:
        return {"ok": False, "error": f"topic must be one of {sorted(_TOPICS)}"}
    from services.polly_kit import kit_actions, kit_context
    from services.polly_tracker import session_context_text
    if topic == "week" and state.balance.get("is_unlimited"):
        return _monday_board(state)
    playbook = R._coach_say(intent, state.profile_context, state.notes, state.scrape,
                            kit=state.kit, coach_moves=state.coach_moves) or ""
    if topic in ("kit", "profile", "replies"):
        state.kit_actions = kit_actions(state.kit)
    return {
        "ok": True,
        "topic": topic,
        "playbook": playbook[:2500],
        "kit": kit_context(state.kit)[:1500],
        "tracker": session_context_text(state.tracker_ctx)[:1200],
    }


def _monday_board(state: TurnState) -> Dict[str, Any]:
    """Pro's week is the Monday board, shown as its own card."""
    from services.pro_manager import board_summary, load_board, week_key
    try:
        board = load_board(state.db(), state.creator_id, kit=state.kit)
    except Exception as err:
        print(f"[Polly] board load failed: {err}")
        state.db().rollback()
        return {"ok": False, "error": "board unavailable"}
    state.board = board
    state.notes["board_week"] = week_key()
    state.final_say = board_summary(board, state.first)
    return {
        "ok": True,
        "topic": "week",
        "board_card_shown": True,
        "left_this_week": [t["label"] for t in board["tasks"] if not t["done"]],
    }


def save_profile_facts(state: TurnState, args: Dict[str, Any]) -> Dict[str, Any]:
    R = _routes()
    saved: List[str] = []
    city = str(args.get("city") or "").strip()
    country = str(args.get("country") or "").strip()
    draft_updated = False
    rejected_location = bool(city and country) and not parse_location_reply(f"{city}, {country}")
    if rejected_location:
        city = country = ""
    if city and country:
        display = f"{city}, {country}"
        state.notes["location"] = display
        R._persist_shipping_location(state.creator_id, city, country)
        saved.append("location")
        card = last_thread_pitch(state.messages)
        pending = state.notes.pop("pending_batch", None)
        if pending and pending.get("brand_ids"):
            res = draft_pitch_batch(state, {"brand_ids": pending["brand_ids"]})
            if state.final_say and res.get("status") == "drafted":
                state.final_say = f"Got it, {display}. " + state.final_say.removeprefix("Done. ")
            draft_updated = bool(res.get("ok"))
        elif _fill_batch_location(state, city, country, display):
            draft_updated = True
        elif card and pitch_has_placeholder(card.get("body") or ""):
            updated = apply_location_to_pitch(card, city, country)
            state.pitch_update = updated
            state.pitch = updated
            remember_outbox(state, updated)
            draft_updated = True
            state.add_chips(pitch_confirm_chips({
                "id": updated.get("brand_id"), "name": updated.get("brand_name"),
            }))
    if args.get("brand_country"):
        from services.thanos.country_focus import set_focus
        state.notes, focus = set_focus(state.notes, args.get("brand_country"))
        saved.append("brand_country")
        if focus:
            state.notes.pop("last_batch_ids", None)  # the next "find brands" starts from that country
    prefs: Dict[str, Any] = {}
    if args.get("gifted_only") is not None:
        prefs["gifted_only"] = bool(args.get("gifted_only"))
    followers = _int(args.get("followers"))
    if followers:
        try:
            from services.creator_stats import save_override
            state.notes = save_override(state.db(), state.creator_id, state.notes, followers)
            saved.append("followers")
        except Exception as err:
            print(f"[Polly] follower override skipped: {err}")
            state.db().rollback()
    pitch_raw = {k: args[k] for k in PITCH_PREF_KEYS if args.get(k) not in (None, "", [])}
    pitch_raw.update({k: None for k in (args.get("clear_pitch_prefs") or []) if k in PITCH_PREF_KEYS})
    prefs.update(clean_pitch_prefs(pitch_raw))
    for key in ("avoid_categories", "avoid_retailers", "allow_categories"):
        vals = [str(v).strip().lower() for v in (args.get(key) or []) if str(v).strip()]
        if vals:
            prefs[key] = vals
    if prefs:
        state.notes = merge_prefs(state.notes, prefs)
        saved.append("preferences")
    pitch_saved = sorted(k for k in prefs if k in PITCH_PREF_KEYS)
    patch = {k: args.get(k) for k in ("goal_30d", "stage", "niche", "biggest_challenge", "dream_brands")
             if args.get(k)}
    if patch:
        state.notes = merge_notes_patch(state.notes, patch)
        saved.extend(sorted(patch))
    if patch.get("niche"):
        # A niche they tell Polly is a Settings change: write the record so every tool agrees.
        from services.creator_niches import save_creator_niches
        recorded = save_creator_niches(state.db(), state.creator_id, stated_niches(state.notes))
        if recorded:
            state.notes["niche"] = recorded
            state.creator = {**(state.creator or {}), "creator_niches": recorded, "niche": json.dumps(recorded)}
    out = {"ok": True, "saved": saved, "draft_city_filled": draft_updated}
    if pitch_saved:
        out["pitch_prefs_saved"] = pitch_saved
        out["pitch_prefs_now"] = pitch_prefs_line(get_prefs(state.notes)) or "default pitch"
        out["explain"] = ("Confirm in one line, e.g. \"Saved. I won't include engagement in future pitches.\" "
                          "These apply to every new pitch, including Autopilot. The card already on screen "
                          "only changes if you call edit_pitch. You may advise against a preference once, "
                          "but never refuse it.")
    if rejected_location:
        out["location_not_saved"] = "That isn't a city and country. Ask where they ship from."
    return out


def fix_draft_handle(state: TurnState, args: Dict[str, Any]) -> Dict[str, Any]:
    keep = str(args.get("correct_handle") or "").strip().lstrip("@")
    drop = str(args.get("wrong_handle") or "").strip().lstrip("@")
    card = last_thread_pitch(state.messages)
    if not card:
        return {"ok": False, "status": "no_draft_on_screen"}
    if not keep or keep.lower() == drop.lower():
        return {"ok": False, "error": "correct_handle must differ from wrong_handle"}
    updated = apply_handle_revision_to_pitch(card, keep, drop)
    state.pitch_update = updated
    state.pitch = updated
    remember_outbox(state, updated)
    state.add_chips(pitch_confirm_chips({"id": updated.get("brand_id"), "name": updated.get("brand_name")}))
    return {"ok": True, "status": "draft_updated", "brand": updated.get("brand_name")}


def remember_outbox(state: TurnState, pitch: Dict[str, Any], brand_id: Any = None, fresh: bool = False) -> None:
    """Keep the pitch on screen server-side, so 'Send for me' sends exactly this text to this inbox (the client
    can't redirect it). Called on every draft AND every edit: an edit that only changed the card used to send the
    original draft. An edit never reopens a pitch already sent; a fresh draft (fresh=True) replaces it."""
    bid = str(brand_id or (pitch or {}).get("brand_id") or "")
    if not pitch or not pitch.get("email") or not bid:
        return
    outbox = dict(state.notes.get("pitch_outbox") or {})
    current = outbox.get(bid)
    if isinstance(current, dict) and current.get("sent_at") and not fresh:
        return
    outbox.pop(bid, None)
    outbox[bid] = {k: pitch.get(k) for k in ("brand_id", "brand_name", "email", "subject", "body")}
    state.notes["pitch_outbox"] = dict(list(outbox.items())[-10:])


def _sent_at(state: TurnState, card: Dict[str, Any]) -> str:
    entry = (state.notes.get("pitch_outbox") or {}).get(str(card.get("brand_id") or ""))
    return str(entry.get("sent_at") or "") if isinstance(entry, dict) else ""


def edit_pitch(state: TurnState, args: Dict[str, Any]) -> Dict[str, Any]:
    instruction = str(args.get("instruction") or state.user_text or "").strip()
    card = last_thread_pitch(state.messages)
    if not card:
        return {"ok": False, "status": "no_draft_on_screen",
                "explain": "There's no pitch card in this chat to edit. Offer to draft one."}
    brand = card.get("brand_name") or card.get("name")
    named = str(args.get("brand_name") or "").strip()
    if named and brand and not brand_names_agree(named, brand):
        return {"ok": False, "status": "other_brand_on_screen", "brand": brand,
                "explain": f"The pitch on screen is for {brand}. Offer to draft {named} first."}
    if not instruction:
        return {"ok": False, "error": "instruction required"}
    sent_at = _sent_at(state, card)
    if sent_at:
        return {"ok": False, "status": "already_sent", "brand": brand, "sent_at": sent_at,
                "explain": "This pitch was already sent, so an edit can't reach the brand. Say so plainly, and "
                           "offer to put the new angle in the follow-up or in their next pitches."}
    from services.polly_pitch_edit import creator_text_for
    recent = [m.get("content") for m in reversed(state.messages or [])
              if isinstance(m, dict) and m.get("role") == "user"][:6]
    result = revise_pitch(card, instruction, creator_text=creator_text_for(instruction, recent))
    saved_pref = bool(result.get("pref"))
    if saved_pref:
        state.notes = merge_prefs(state.notes, result["pref"])
    if not result.get("changed"):
        return {"ok": False, "status": "not_changed", "brand": brand,
                "why_not": result.get("why_not") or "", "saved_for_future_pitches": saved_pref,
                "explain": "The pitch did NOT change. Say so plainly and give why_not. Never say it was updated."}
    updated = apply_pitch_prefs(result["pitch"], state.notes, rewrite=False)
    state.pitch_update = updated
    state.pitch = updated
    remember_outbox(state, updated)
    state.add_chips(pitch_confirm_chips({"id": updated.get("brand_id"), "name": updated.get("brand_name")}))
    return {"ok": True, "status": "pitch_updated", "brand": brand, "version": updated.get("version"),
            "saved_for_future_pitches": saved_pref, "card_shows": "Updated just now"}


def _reply_thread(state: TurnState, brand_id: Optional[int], name: str) -> Dict[str, str]:
    """Inbox and subject of the pitch they're replying to: the Autopilot send, else the chat card."""
    if brand_id:
        cur = state.db().cursor()
        try:
            cur.execute(
                "SELECT to_email, subject FROM polly_autopilot_queue "
                "WHERE creator_id = %s AND brand_id = %s AND status = 'sent' LIMIT 1",
                (state.creator_id, brand_id),
            )
            row = cur.fetchone()
            if row:
                return {"email": row[0] or "", "subject": row[1] or ""}
        except Exception:
            state.db().rollback()
    for msg in reversed(state.stored_messages or state.messages or []):
        pitch = msg.get("pitch") if isinstance(msg, dict) else None
        if not isinstance(pitch, dict) or pitch.get("is_reply"):
            continue
        same_id = brand_id and _int(pitch.get("brand_id")) == brand_id
        if same_id or brand_names_agree(name, pitch.get("brand_name")):
            return {"email": pitch.get("email") or "", "subject": pitch.get("subject") or ""}
    return {"email": "", "subject": ""}


def draft_brand_reply(state: TurnState, args: Dict[str, Any]) -> Dict[str, Any]:
    from services.paid_ask import (
        ADDRESS_LINE, USAGE_DAYS, ad_usage_ask, free_teaser, interested_reply, mailto, paid_offer_reply,
        reply_preview, usage_rate,
    )
    from services.polly_gigs import creator_followers

    posted = str(args.get("moment") or "").strip().lower() == "posted"
    reply_type = str(args.get("reply_type") or "gifted_yes").strip().lower()
    if not posted and reply_type in ("question", "redirect", "problem", "other"):
        # Not a yes: no template card. Polly answers what the brand actually said, in chat, free.
        return {"ok": True, "status": "answer_in_chat", "reply_type": reply_type,
                "how": "Help them answer what the brand actually said, in 2-4 lines they can paste: answer the "
                       "question, forward to the person named, or sort the delivery problem with the brand. No "
                       "template, no placeholders, and use the real brand name."}
    name = str(args.get("brand_name") or "").strip()
    if name.lower() in ("this brand", "the brand", "brand"):
        name = ""  # a placeholder, not a brand: never write a reply to "this brand"
    row = find_brand(state, brand_id=args.get("brand_id"), brand_name=name)
    brand_id = _int((row or {}).get("id") or args.get("brand_id"))
    brand_name = (row or {}).get("name") or name
    if not brand_name:
        return {"ok": False, "error": "Which brand? Pass brand_name."}
    followers = creator_followers(state.scrape) or None
    rate = usage_rate(followers)
    thread = _reply_thread(state, brand_id, brand_name)
    first = state.first or ""
    paid_offer = not posted and reply_type == "paid_offer"
    if posted:
        mail = ad_usage_ask(brand_name, first, followers, subject=thread["subject"])
    elif paid_offer:
        mail = paid_offer_reply(brand_name, first, str(args.get("offer_amount") or ""), subject=thread["subject"])
    else:
        creator = state.creator or {}
        full = " ".join(p for p in (creator.get("first_name"), creator.get("last_name")) if p).strip()
        shipping = resolve_pitch_location(state.creator, state.scrape, state.notes)
        ship_to = "" if shipping.get("needs_location") else str(shipping.get("display") or "")
        address = creator.get("shipping_address")
        mail = interested_reply(brand_name, first, full, ship_to, followers,
                                subject=thread["subject"], address=address if isinstance(address, dict) else None)
    free = not state.balance.get("is_unlimited")
    # A brand answering is the moment that matters most: free creators get their reply written too. Only the
    # post-content ad-usage ask stays on Pro.
    if free and posted:
        state.final_say = free_teaser(brand_name, followers, posted=posted)
        state.paywall_payload = {
            "brand_name": brand_name,
            "brand_id": brand_id,
            "kind": "reply",
            "preview": reply_preview(mail["body"]),
        }
        state.add_chips(paywall_unlock_chips({"id": brand_id, "name": brand_name}))
        state.paywall_moment = {"moment": "paid_reply", "brand_id": brand_id}
        return {"ok": True, "status": "pro_only", "brand": brand_name, "usage_rate": rate}
    state.pitch = {
        "brand_id": brand_id,
        "brand_name": brand_name,
        "subject": mail["subject"],
        "body": mail["body"],
        "email": thread["email"] or None,
        "mailto": mailto(thread["email"], mail["subject"], mail["body"]),
        "is_reply": True,
        "reply_kind": "ad_usage" if posted else ("paid_offer" if paid_offer else "interested"),
    }
    state.brands = []
    try:
        tracker.add_event(
            state.db(), state.creator_id, "ad_usage_asked" if posted else "paid_ask_drafted",
            f"{'Ad usage ask' if posted else 'Reply + usage rate'} · {brand_name}",
            brand_id=brand_id, event_data={"usage_rate": rate},
        )
    except Exception as err:
        print(f"[Polly] reply event skipped: {err}")
        state.db().rollback()
    needs_street = ADDRESS_LINE in mail["body"]
    if paid_offer:
        say = (f"Here's your reply to **{brand_name}**: a yes that pins down the budget, deliverables and usage "
               "before you film. **Send it as a reply in your thread with them.**")
    elif posted:
        say = (f"Here's the ask for **{brand_name}**: {USAGE_DAYS} days of ad usage for **${rate}**, "
               "raw file included. Send it as a reply in your thread with them.")
    else:
        say = (f"Here's your reply to **{brand_name}**. It gives your shipping address and offers "
               f"{USAGE_DAYS} days of ad usage for **${rate}**. Brands that gift often pay for usage, and "
               "asking now costs nothing.")
        if needs_street:
            say += " **Fill in your street address** before you send."
    if free and not _paywall_seen_recently({"paywall_at": state.notes.get("reply_moment_at")}, days=3):
        # One Pro line per reply: the reply moment (routes/polly._reply_moment) may already have sold it.
        state.notes["reply_moment_at"] = datetime.now(timezone.utc).isoformat()
        from services.pro_offer import SHORT
        say += f"\n\nOn Pro I keep this going for you: {SHORT[0].lower() + SHORT[1:]}, follow-ups included."
    state.final_say = say
    return {
        "ok": True,
        "status": "reply_drafted",
        "brand": brand_name,
        "moment": "posted" if posted else "interested",
        "usage_rate": f"${rate} for {USAGE_DAYS} days of ad use",
        "reply_card_shown": True,
        "needs_street_address": needs_street,
    }


def offer_pro(state: TurnState, args: Dict[str, Any]) -> Dict[str, Any]:
    name = str(args.get("brand_name") or "").strip()
    target = state.paywall_brand()
    if name:
        row = find_brand(state, brand_name=name)
        if row:
            target = {"id": row.get("id"), "name": row.get("name")}
    state.add_chips(paywall_unlock_chips(target))
    state.paywall_moment = {"moment": "offer", "brand_id": (target or {}).get("id")}
    return {
        "ok": True,
        "price": "$19/mo",
        "pro_does": pro_offer.RULE + " No approval step. "
                    "Every Monday a board with the week: setup, paid briefs to apply to, and replies to send. "
                    "When a brand says yes, "
                    "Polly writes the reply with a usage rate to run the video as an ad. To change who gets "
                    "pitched they adjust niche and targets in Settings.",
        "free_path": "Follow-ups are free. Publishing the kit is free. Drafts left unsent for 7 days "
                     "give the free pitch back.",
        "button_shown_for": (target or {}).get("name"),
    }


def pause_outreach(state: TurnState, args: Dict[str, Any]) -> Dict[str, Any]:
    """Stop / pause / resume what gets sent for them. The only way Polly may say anything is paused."""
    from services.outreach_pause import apply

    action = str(args.get("action") or "").strip()
    result = apply(state.db(), state.creator_id, action)
    if not result.get("ok"):
        return result
    if not result.get("has_autopilot") and action != "stop_followups":
        result["status"] = "nothing_running"
        result["say"] = ("Nothing sends on its own for them: Autopilot isn't set up, and pitches only go out "
                         "when they tap send.")
        return result
    if action == "pause_all":
        result["status"] = "paused"
        result["say"] = ("Autopilot is now off: no new pitches and no follow-ups go out until they switch it "
                         "back on (here, or in Autopilot settings).")
    elif action == "stop_followups":
        result["status"] = "followups_stopped"
        result["say"] = (f"Follow-ups are off: {result.get('followups_cancelled') or 0} scheduled follow-up(s) "
                         "cancelled, and new pitches go out without follow-ups.")
    else:
        result["status"] = "resumed"
        result["say"] = "Autopilot is back on, with follow-ups. Pitches go out on their next send day."
    return result


# ----- registry -------------------------------------------------------------

def _obj(props: Dict[str, Any], required: Optional[List[str]] = None) -> Dict[str, Any]:
    out: Dict[str, Any] = {"type": "object", "properties": props}
    if required:
        out["required"] = required
    return out


_STR = {"type": "string"}
_INT = {"type": "integer"}
_BOOL = {"type": "boolean"}

def recorded_radar_niche(creator: Optional[Dict[str, Any]]) -> str:
    """The creator's niche as recorded at onboarding / Settings, in their order, as a radar key.
    Never the profile scrape: a 'lifestyle' scrape would search home for a fitness creator."""
    from services.polly_discovery import onboarding_niches
    from services.radar_extract import radar_niche

    for picked in onboarding_niches(creator):
        key = radar_niche(picked)
        if key:
            return key
    return ""


def typed_radar_niches(text: Any) -> List[str]:
    """Every radar niche named in what the creator typed ('skincare and makeup' -> both)."""
    from services.radar_extract import NICHE_ALIASES, radar_niche, video_niches

    low = str(text or "").lower()
    found = video_niches({"caption": low})
    found += [key for alias, key in NICHE_ALIASES.items() if re.search(rf"\b{re.escape(alias)}\b", low)]
    found.append(radar_niche(low))
    return [n for n in dict.fromkeys(found) if n]


def radar_ctx(state: TurnState, niche: str = "") -> Dict[str, Any]:
    scrape, notes = state.scrape or {}, state.notes or {}
    override = notes.get("stats_override") if isinstance(notes.get("stats_override"), dict) else {}
    try:
        followers = int(override.get("followers") or scrape.get("follower_count") or 0)
    except (TypeError, ValueError):
        followers = 0
    return {
        "creator_id": state.creator_id,
        "niche": niche or recorded_radar_niche(state.creator),
        "followers": followers,
        "country": None,  # country is not a brand-matching signal for creators
        "is_pro": bool((state.balance or {}).get("is_unlimited")),
        "exclude_brand_ids": list(notes.get("pitched_brand_ids") or []),
        "avoid_categories": list(get_prefs(notes).get("avoid_categories") or []),
        "profile": radar_profile(state),
    }


def radar_profile(state: TurnState) -> Dict[str, str]:
    """What the creator posts about, so the radar's queries target their sub-niches."""
    scrape, creator = state.scrape or {}, state.creator or {}
    themes = scrape.get("content_themes") or []
    if isinstance(themes, str):
        themes = [themes]
    from services.polly_discovery import onboarding_niches

    parts = [str(t) for t in themes[:6] if t]
    picked = onboarding_niches(creator)
    if picked:
        parts.insert(0, ", ".join(picked))
    return {"themes": "; ".join(dict.fromkeys(parts))[:300],
            "country": ""}


_RADAR_NOTES = {
    "daily_limit": "I've used today's searches. Here's what I found earlier, and I'll have fresh results tomorrow.",
    "budget": "I've used today's searches. Here's what I found earlier, and I'll have fresh results tomorrow.",
    "source_down": "TikTok search isn't answering right now, so here's what I found earlier.",
}


def find_gifting_brands(state: TurnState, args: Dict[str, Any]) -> Dict[str, Any]:
    from services import gifting_radar as radar

    last = state.notes.get("radar_last") if isinstance(state.notes.get("radar_last"), dict) else {}
    from services.radar_extract import radar_niche

    more = bool(args.get("more"))
    asked = radar_niche(args.get("niche"))
    # A niche other than their recorded one only when they typed it this turn, never the model's guess.
    if asked and asked not in typed_radar_niches(state.user_text):
        asked = ""
    niche = str(asked or (last.get("niche") if more else "") or "").strip()
    ctx = radar_ctx(state, niche)
    kind = str(args.get("signal_type") or (last.get("signal_type") if more else "") or "any").lower()
    ctx["signal_type"] = kind if kind in ("gifted", "paid", "affiliate") else "any"
    ctx["offset"] = int(last.get("offset") or 0) + radar.PAGE if more and last else 0
    try:
        if not ctx["is_pro"] and radar.free_radar_used(state.db(), state.creator_id):
            from services.polly_persona import persona_radar_paywall_say
            from services.radar_extract import radar_niche
            shown = radar_niche(ctx["niche"]) or last.get("niche") or ""
            state.final_say = persona_radar_paywall_say(shown)
            state.add_chips(paywall_unlock_chips(None))
            state.paywall_moment = {"moment": "radar"}
            return {"ok": True, "status": "pro_only",
                    "explain": "Their one free radar search is used. The paywall is shown; don't search."}
        out = radar.search(state.db(), ctx)
    except Exception as err:
        print(f"[Polly] radar failed: {err}")
        state.db().rollback()
        return {"ok": False, "error": "radar unavailable"}
    status = out.get("status")
    if status == "needs_niche":
        return {"ok": True, "status": "needs_niche",
                "explain": "Ask which niche to search (skincare, makeup, haircare, fashion, fitness, food...)."}
    if status == "excluded_category":
        return {"ok": True, "status": "excluded_category", "niche": out.get("niche"),
                "explain": "They told you to skip this category. Ask if they want it back on."}
    state.radar = out
    state.notes["radar_last"] = {"run_id": out.get("run_id"), "niche": out.get("niche"),
                                 "offset": out.get("offset") or 0, "signal_type": ctx["signal_type"]}
    state.brands = []
    if status == "searching":
        state.final_say = (f"I'm checking recent TikTok posts for brands gifting **{out['niche']}** creators "
                           "your size. It takes about a minute, and the brands will show up below with real "
                           "example posts.")
        return {"ok": True, "status": "searching", "niche": out.get("niche")}
    lead = _RADAR_NOTES.get(out.get("note") or "", "")
    if status == "found":
        tap = ("**Pitch** or **Find contact & pitch brand**"
               if any(b.get("contact") == "find_contact" for b in out["brands"]) else "**Pitch**")
        say = (f"These brands are gifting **{out['niche']}** creators your size right now. Tap {tap} "
               "and I'll write it, mentioning what they've been doing.")
    elif status == "weak":
        say = out["intro"]
    else:
        say = out["intro"] + " The **Directory** still has brands to pitch in the meantime."
    state.final_say = f"{lead}\n\n{say}".strip() if lead else say
    return {
        "ok": True, "status": status, "niche": out.get("niche"), "served_from": out.get("served_from"),
        "brands": [{"name": b["name"], "evidence": b["evidence"], "contact": b["contact"]} for b in out["brands"]],
        "cards_shown": bool(out["brands"]),
    }


def get_content_stats(state: TurnState, args: Dict[str, Any]) -> Dict[str, Any]:
    from services.polly_content import content_stats, niche_summary, stats_brief
    stats = content_stats(state.scrape)
    fresh = _pitch_stats(state)
    snap = fresh.get("snap") or {}
    out = {
        "ok": True,
        "stats": stats,
        "summary": stats_brief(stats),
        "niche": niche_summary(state.scrape, state.creator, state.kit),
        "followers": snap.get("followers") or None,
        "stats_freshness": fresh.get("line") or None,
    }
    if not stats.get("enough"):
        out["explain"] = ("Too few posts synced to read patterns. Give general advice, say so, and don't quote "
                          "numbers beyond what's here.")
    return out


def content_assist(state: TurnState, args: Dict[str, Any]) -> Dict[str, Any]:
    from services.polly_content import run_task
    task = str(args.get("task") or "").strip().lower()
    return run_task(task, state.scrape, state.creator, state.kit, args)


TOOLS: List[Dict[str, Any]] = [
    {
        "name": "search_directory",
        "description": "Look up one company by name in the brand directory. Use whenever the creator "
                       "names a brand or asks whether a brand is available. Shows its card if found, "
                       "or similar directory brands if not. Never say a brand is or isn't in the "
                       "directory without calling this.",
        "parameters": _obj({"name": {**_STR, "description": "Company name only, e.g. Gucci"}}, ["name"]),
        "handler": search_directory,
    },
    {
        "name": "suggest_brands",
        "description": "Show fresh brand matches as cards (gifted PR / directory brands for this creator's "
                       "niche). Use for 'more brands', 'who should I pitch', 'next', or after a send when "
                       "they want the next target.",
        "parameters": _obj({"deal": {**_STR, "enum": ["gifted", "paid"],
                                     "description": "Only if they asked for gifted or paid specifically"}}),
        "handler": suggest_brands,
    },
    {
        "name": "browse_brands",
        "description": "Search the whole directory for a category, sub-niche or keyword they ask for "
                       "('find me K-beauty brands', 'matcha', 'automotive', 'sustainable fashion', "
                       "'teacher brands'), even outside their saved niche. Shows cards. Only name brands "
                       "it returns.",
        "parameters": _obj({"query": {**_STR, "description": "What they asked for, e.g. K-beauty"}}, ["query"]),
        "handler": browse_brands,
    },
    {
        "name": "draft_pitch",
        "description": "Write the pitch email for one brand and show it as a card. Only when they want "
                       "to pitch/contact that brand (or tapped its button). The card exists only after this "
                       "returns status=drafted; never say a pitch is ready or coming without calling it. "
                       "Brands outside the directory need to_email (ask them for the brand's PR email). "
                       "When they give an address for any brand (a different inbox, a retry after a "
                       "bounce), pass it as to_email; their address wins over the directory's. Server "
                       "checks credits; if they're out it returns locked and shows the paywall. Use "
                       "followup=true for a follow-up to a directory brand they already pitched.",
        "parameters": _obj({
            "brand_name": {**_STR, "description": "The company they mean, exactly as named"},
            "brand_id": {**_INT, "description": "Directory id, only if it is that same company"},
            "to_email": {**_STR, "description": "Inbox the creator gave for this brand, exactly as typed"},
            "followup": _BOOL,
            "confirm_cold": {**_BOOL, "description": "They chose to pitch anyway after a low-reply warning"},
        }),
        "handler": draft_pitch,
    },
    {
        "name": "log_pitch_sent",
        "description": "Record that the creator sent a pitch from their inbox ('I sent it', 'done', "
                       "'emailed them'), including brands outside the directory they emailed themselves. "
                       "Omit the brand to log the unsent draft. Refuses if the latest pitch is locked or "
                       "the draft still needs a city. Only this tool may log a send.",
        "parameters": _obj({"brand_name": _STR, "brand_id": _INT}),
        "handler": log_pitch_sent,
    },
    {
        "name": "log_brand_update",
        "description": "Record any news the creator reports about a brand: a reply (interested, rejected, "
                       "question), PR shipped or received, content posted, payment, bounce, the pitch "
                       "wasn't actually sent, or still no reply. Call it even if the brand isn't in "
                       "tracker_tasks; the server finds it. Also kit_published. 'They're sending me products / "
                       "goodies / a box' is a gifted yes: replied_interested (the Tracker records the gifted win). "
                       "reply_mistake when a logged reply wasn't real: they tapped by mistake, they can't find "
                       "it, or 'they didn't actually reply' (the reply is removed).",
        "parameters": _obj({
            "event": {**_STR, "enum": sorted(_EVENTS)},
            "brand_name": _STR,
            "brand_id": _INT,
        }, ["event"]),
        "handler": log_brand_update,
    },
    {
        "name": "get_pitch_status",
        "description": "Read where things stand with a brand (or all brands): status (Drafted, Sent, "
                       "Replied, Shipping, Content due, Posted, Dropped; Applied / Picked / Not this time "
                       "for open PR campaigns), who acts next, and brand signals (how many creators "
                       "pitched it in the last 30 days, when it last replied to anyone, whether it opened "
                       "their kit). Use for 'did X reply', 'what's happening with X', 'where are my "
                       "pitches', 'should I follow up'. Only state what it returns.",
        "parameters": _obj({"brand_name": {**_STR, "description": "Omit for an overview of all brands"},
                            "brand_id": _INT}),
        "handler": get_pitch_status,
    },
    {
        "name": "find_paid_gigs",
        "description": "Show live paid UGC briefs they can apply to (pulled from AspireIQ, LinkedIn and "
                       "other boards). Use for paid UGC / gigs / who pays. Not for gifted PR. "
                       "If locked_for_pro > 0, say that many more are on the Paid UGC tab with Pro; "
                       "never describe gigs that weren't returned.",
        "parameters": _obj({"more": {**_BOOL, "description": "Next page of gigs already shown"}}),
        "handler": find_paid_gigs,
    },
    {
        "name": "get_coaching_facts",
        "description": "Get this creator's real kit, tracker and playbook facts before coaching on "
                       "their kit, profile, getting more replies, rates, what to do this week, or how "
                       "the app works.",
        "parameters": _obj({"topic": {**_STR, "enum": sorted(_TOPICS)}}, ["topic"]),
        "handler": get_coaching_facts,
    },
    {
        "name": "save_profile_facts",
        "description": "Save facts the creator just told you: shipping city + country (also fills the "
                       "draft's [CITY, COUNTRY]), gifted-only or open to paid, categories or retailers to "
                       "avoid, goal, stage, niche, biggest challenge, dream brands, and standing pitch "
                       "preferences for every future pitch (what to lead with, which platforms, offer, "
                       "deliverables, usage rights, tone, their own template).",
        "parameters": _obj({
            "city": _STR, "country": _STR,
            "gifted_only": _BOOL,
            "show_engagement_rate": {**_BOOL, "description": "false when they don't want engagement in pitches"},
            "lead_metric": {**_STR, "enum": ["followers", "views", "engagement", "none"]},
            "platforms": {"type": "array", "items": {**_STR, "enum": ["tiktok", "instagram", "youtube",
                                                                       "pinterest", "facebook", "twitch", "x"]},
                          "description": "Only the platforms they want mentioned in pitches"},
            "offer_type": {**_STR, "enum": ["gifted_post", "gifted_ugc", "gifted_ugc_photos", "paid_only"]},
            "deliverables": {**_STR, "description": "Exactly as they say it, e.g. 1 organic TikTok + 2 UGC videos"},
            "usage_rights_months": {**_INT, "description": "Months of usage rights to offer; 0 = none"},
            "tone": {**_STR, "enum": ["friendly", "professional"]},
            "custom_template": {**_STR, "description": "Their own pitch text, verbatim. Slots: {{brand}}, "
                                                       "{{product}}, {{first_name}}, {{handle}}, {{city}}, {{kit_url}}"},
            "clear_pitch_prefs": {"type": "array", "items": _STR,
                                  "description": "Pitch preference names to reset to default"},
            "followers": {**_INT, "description": "Their current follower count when they correct it "
                                                 "('I have 4k now' = 4000). Used in every pitch until a "
                                                 "sync shows more."},
            "avoid_categories": {"type": "array", "items": _STR},
            "allow_categories": {"type": "array", "items": _STR,
                                 "description": "Categories they excluded before and now want back"},
            "avoid_retailers": {"type": "array", "items": _STR},
            "goal_30d": _STR, "stage": _STR, "niche": _STR,
            "biggest_challenge": _STR, "dream_brands": _STR,
            "brand_country": {**_STR, "description": "When they want brands from one country ('focus on Canadian "
                                                     "brands', 'UK brands only'): that country. 'any' when they "
                                                     "want every country again. Brand matches then favour brands "
                                                     "based in or shipping from it."},
        }),
        "handler": save_profile_facts,
    },
    {
        "name": "fix_draft_handle",
        "description": "Correct the creator's social handle inside the pitch draft on screen.",
        "parameters": _obj({"correct_handle": _STR, "wrong_handle": _STR}, ["correct_handle"]),
        "handler": fix_draft_handle,
    },
    {
        "name": "edit_pitch",
        "description": "Change the pitch on screen the way the creator asks: remove engagement numbers, "
                       "update a follower count they give, shorter, more professional, different "
                       "deliverables, etc. The only way a pitch changes. Only after it returns "
                       "status=pitch_updated may you say the pitch changed; if not_changed, say it didn't "
                       "and why. saved_for_future_pitches=true means the rule also applies to every "
                       "future pitch, so tell them that. Use it too when they paste their own text for the "
                       "pitch or say 'add what I sent above' (the server finds their text and keeps it word for "
                       "word), and for 'go back to the original' (restores the first version).",
        "parameters": _obj({
            "instruction": {**_STR, "description": "What to change, in the creator's words"},
            "brand_name": {**_STR, "description": "Only if they named the brand whose pitch to edit"},
        }, ["instruction"]),
        "handler": edit_pitch,
    },
    {
        "name": "draft_brand_reply",
        "description": "Write the creator's reply to a brand that answered. moment=interested with reply_type: "
                       "gifted_yes (they'll send product: shipping address plus a paid usage rate), "
                       "paid_offer (they offered money: confirm budget, deliverables, brief and usage terms; "
                       "pass offer_amount if they said it), question (the brand asked something), redirect "
                       "(forward to someone else / another inbox), problem (delivery issue, wrong address), "
                       "other. moment=posted: the ask after they posted ('can you run this as an ad?'). Read "
                       "what the brand said before picking reply_type; never use gifted_yes for a paid offer.",
        "parameters": _obj({
            "brand_name": _STR,
            "brand_id": _INT,
            "moment": {**_STR, "enum": ["interested", "posted"]},
            "reply_type": {**_STR, "enum": ["gifted_yes", "paid_offer", "question", "redirect", "problem", "other"]},
            "offer_amount": {**_STR, "description": "The amount the brand offered, as they wrote it, e.g. $150"},
        }, ["brand_name"]),
        "handler": draft_brand_reply,
    },
    {
        "name": "find_gifting_brands",
        "description": "Gifting Radar (beta): search recent public TikTok posts for brands that are gifting or "
                       "paying creators like this one (size, niche), with real example videos. Use for 'which "
                       "brands are sending PR right now', 'who gifts small creators', 'who's gifting in "
                       "skincare'. The brand cards and example videos render on screen; the server writes "
                       "the reply.",
        "parameters": _obj({
            "niche": {**_STR, "description": "Only if they named one; defaults to their niche"},
            "signal_type": {**_STR, "enum": ["gifted", "paid", "affiliate", "any"]},
            "more": {**_BOOL, "description": "true for 'show more brands' after a radar result"},
        }),
        "handler": find_gifting_brands,
    },
    {
        "name": "get_content_stats",
        "description": "What their recent posts show: typical and best views, weakest post, engagement per "
                       "view, trend, posting cadence, top hooks and hashtags, plus niche, themes and kit "
                       "headline. Use for growth questions ('why are my views down?', 'how often should I "
                       "post?', 'what's working?', 'what's my niche?'). Quote only these numbers.",
        "parameters": _obj({}),
        "handler": get_content_stats,
    },
    {
        "name": "content_assist",
        "description": "Write content with them, grounded in their real posts: weekly_plan (this week's "
                       "posts), hooks, script (short video), caption, review (feedback on a post: latest, "
                       "best, worst, a link, or a pasted caption), ideas. Also for a product they were "
                       "gifted ('how do I film the Glow Recipe serum?').",
        "parameters": _obj({
            "task": {**_STR, "enum": ["weekly_plan", "hooks", "script", "caption", "review", "ideas"]},
            "topic": {**_STR, "description": "What it's about, in their words"},
            "product": {**_STR, "description": "Product to feature, if any"},
            "brand": {**_STR, "description": "Brand the content is for, if any"},
            "post": {**_STR, "description": "For review: latest, best, worst, a post URL, or a 1-based index"},
            "draft": {**_STR, "description": "Caption or script they pasted"},
            "goal": {**_STR, "description": "e.g. more views, more followers, land brand deals"},
        }, ["task"]),
        "handler": content_assist,
    },
    {
        "name": "pause_outreach",
        "description": "Actually stop or restart what gets sent from their Gmail. action=pause_all when they "
                       "want nothing sent for now ('stop sending', 'pause', 'don't send emails', 'I'm busy, "
                       "hold off'); stop_followups when they only want follow-ups to stop; resume when they "
                       "want it back on. Say only what it returns.",
        "parameters": _obj({"action": {**_STR, "enum": ["pause_all", "stop_followups", "resume"]}}, ["action"]),
        "handler": pause_outreach,
    },
    {
        "name": "offer_pro",
        "description": "Show the Pro upgrade button ($19/mo) when they ask about Pro, more "
                       "pitches, or credits resetting. Returns the free path too, for when they can't afford it.",
        "parameters": _obj({"brand_name": {**_STR, "description": "Brand they want to pitch next, if any"}}),
        "handler": offer_pro,
    },
]

_BY_NAME: Dict[str, Callable[[TurnState, Dict[str, Any]], Dict[str, Any]]] = {
    t["name"]: t["handler"] for t in TOOLS
}
# Button-only tools: run from a tapped chip, never offered to the model.
_BY_NAME["draft_pitch_batch"] = draft_pitch_batch
_BY_NAME["show_brands"] = show_brands

INTENT_FOR_TOOL = {
    "suggest_brands": "suggest_brands",
    "browse_brands": "suggest_brands",
    "search_directory": "chat",
    "draft_pitch": "generate_pitch",
    "draft_pitch_batch": "generate_pitch",
    "show_brands": "suggest_brands",
    "find_paid_gigs": "suggest_gigs",
    "find_gifting_brands": "find_gifting_brands",
}


def function_declarations() -> List[Dict[str, Any]]:
    return [
        {"name": t["name"], "description": t["description"], "parameters": t["parameters"]}
        for t in TOOLS
    ]


def _lock_unverified(state: TurnState, result: Dict[str, Any]) -> None:
    """Unverified creators read and edit their pitches, but never see the brand's inbox (services.verification)."""
    if not (getattr(state, "pitch", None) or getattr(state, "pitch_batch", None)):
        return
    try:
        from services.verification import MESSAGE, is_unverified, redact_pitch
        if not is_unverified(state.db(), state.creator_id):
            return
    except Exception as err:  # noqa: BLE001
        print(f"[Polly] verification lock skipped: {err}")
        return
    if getattr(state, "pitch", None):
        state.pitch = redact_pitch(state.pitch)
    if getattr(state, "pitch_batch", None):
        state.pitch_batch = [redact_pitch(i) for i in state.pitch_batch]
    if isinstance(result, dict):
        result["outreach_locked"] = True
        result.pop("inbox", None)
        result["explain_lock"] = (MESSAGE + " Say this in one short line after the pitch; never give or guess the "
                                  "brand's email.")


def run_tool(state: TurnState, name: str, args: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    handler = _BY_NAME.get(name)
    args = dict(args or {})
    if not handler:
        return {"ok": False, "error": f"unknown tool {name}"}
    locked = None
    try:
        from services.verification import preview_gate
        locked, args = preview_gate(state.db(), state.creator_id, name, args)
    except Exception as err:  # noqa: BLE001
        print(f"[Polly] preview gate skipped: {err}")
    if locked:
        state.tool_log.append({"name": name, "args": args, "status": locked["status"], "brand_names": [],
                               "result": locked})
        return locked
    try:
        result = handler(state, args) or {}
    except Exception as err:
        print(f"[Polly] tool={name} crashed: {err}")
        try:
            state.db().rollback()
        except Exception:
            pass
        result = {"ok": False, "error": "tool failed"}
    _lock_unverified(state, result)
    names = []
    for key in ("brand", "locked_brand", "unsent_draft"):
        val = result.get(key)
        if isinstance(val, dict):
            val = val.get("name")
        if val:
            names.append(str(val))
    for key in ("brands", "similar_in_directory"):
        for row in result.get(key) or []:
            if isinstance(row, dict) and row.get("name"):
                names.append(row["name"])
    state.tool_log.append({
        "name": name, "args": args, "status": result.get("status") or ("ok" if result.get("ok") else "error"),
        "brand_names": names, "result": result,
    })
    if name in INTENT_FOR_TOOL and result.get("ok"):
        state.intent = INTENT_FOR_TOOL[name]
    print(f"[Polly] tool={name} args={args} status={state.tool_log[-1]['status']}")
    return result
