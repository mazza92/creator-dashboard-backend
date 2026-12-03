"""A creator's brand country focus ('focus on Canadian brands').

Dec 2026: a Canadian creator asked Polly for Canadian brands; Polly agreed but nothing in matching changed. Polly now
saves the country (save_profile_facts.brand_country -> notes["brand_country"]) and Thanos multiplies each brand by
how well it matches:

  home     based there: its website is on that country's domain (.ca, .co.uk, .com.au...) or it lists only that
           country (or that country and one other) as where it ships
  ships    ships there, incl. worldwide
  unknown  no shipping info on file
  no       its shipping regions leave that country out
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlparse

NOTE_KEY = "brand_country"
MULTIPLIER = {"home": 1.8, "ships": 1.0, "unknown": 0.75, "no": 0.25}
TLDS = {
    "CA": (".ca",), "GB": (".co.uk", ".uk"), "AU": (".com.au", ".au"), "NZ": (".co.nz", ".nz"),
    "IE": (".ie",), "FR": (".fr",), "DE": (".de",), "NL": (".nl",), "ES": (".es",), "IT": (".it",),
    "SE": (".se",), "DK": (".dk",), "BE": (".be",), "AT": (".at",), "CH": (".ch",), "PT": (".pt",),
}
_ANY = ("any", "all", "anywhere", "every country", "everywhere", "none", "no preference", "worldwide")
_WORLD = ("worldwide", "global", "international", "all")


def set_focus(notes: Optional[Dict[str, Any]], value: Any) -> Tuple[Dict[str, Any], Optional[str]]:
    """(notes, saved code or None). 'any' clears it; an unknown country leaves notes as they were."""
    from services.creator_country import normalize_code

    out = dict(notes or {})
    text = str(value or "").strip()
    if not text or text.lower() in _ANY:
        out.pop(NOTE_KEY, None)
        return out, None
    low = text.lower()
    for suffix in (" brands", " brand", "-based", " based"):
        low = low.removesuffix(suffix)
    adjectives = {"canadian": "CA", "british": "GB", "english": "GB", "australian": "AU", "american": "US",
                  "irish": "IE", "french": "FR", "german": "DE", "dutch": "NL", "spanish": "ES", "italian": "IT",
                  "kiwi": "NZ", "swedish": "SE", "danish": "DK", "belgian": "BE", "swiss": "CH"}
    code = adjectives.get(low) or normalize_code(low)
    if not code or code == "OTHER":
        return out, out.get(NOTE_KEY)
    out[NOTE_KEY] = code
    return out, code


def focus_of(notes: Optional[Dict[str, Any]]) -> str:
    return str((notes or {}).get(NOTE_KEY) or "").upper()


def _tokens(brand: Dict[str, Any]):
    ships = str(brand.get("ships_to") or "").strip()
    tokens = [t.strip() for t in ships.replace(";", ",").split(",") if t.strip()] if ships else []
    regions = brand.get("regions")
    if isinstance(regions, (list, tuple)):
        tokens += [str(r).strip() for r in regions if str(r).strip()]
    elif isinstance(regions, str) and regions.strip():
        tokens += [t.strip() for t in regions.split(",") if t.strip()]
    return tokens


def match(brand: Dict[str, Any], code: str) -> str:
    """home | ships | unknown | no. Pure."""
    from services.creator_country import tokens_codes

    host = (urlparse(str(brand.get("website") or "") if "://" in str(brand.get("website") or "")
                     else "https://" + str(brand.get("website") or "")).hostname or "").lower()
    if host and any(host.endswith(t) for t in TLDS.get(code, ())):
        return "home"
    tokens = _tokens(brand)
    if not tokens:
        return "unknown"
    world = any(t.lower() in _WORLD for t in tokens)
    covered = [t for t in tokens if code in tokens_codes(t)]
    if covered and not world and len(tokens) <= 2:
        return "home"
    if covered or world:
        return "ships"
    return "no"


def multiplier(brand: Dict[str, Any], code: str) -> float:
    return MULTIPLIER[match(brand, code)] if code else 1.0


def sql_params(code: str) -> Dict[str, Any]:
    """ILIKE patterns that bring a country's brands to the front of Thanos's candidate read."""
    from services.creator_country import SERVED_COUNTRIES

    if not code:
        return {"focus_sites": ["__none__"], "focus_regions": ["__none__"]}
    sites = [f"%{t}" for t in TLDS.get(code, ())] + [f"%{t}/%" for t in TLDS.get(code, ())]
    names = {code, "UK" if code == "GB" else code}
    served = SERVED_COUNTRIES.get(code)
    if served:
        names.add(str(served[0]))
    regions = [f'%"{n}"%' for n in names]
    return {"focus_sites": sites or ["__none__"], "focus_regions": regions}
