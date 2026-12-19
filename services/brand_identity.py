"""Does a brand's name belong to its website? (Dec 2026)

Curated intake sometimes stored the ad account's page name with another brand's landing page: "SHEIN" with
masonhome.in, "A Place for Mom" with respectedroots.com. A pitch then opens "Hi SHEIN team" in Mason Home's inbox.
Atlas holds such drafts back from publishing, and Autopilot holds any queued pitch to one. Pure, no network.
"""
import re
import unicodedata
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

# Words that say nothing about which brand it is.
GENERIC = {
    "the", "and", "for", "by", "of", "co", "com", "inc", "llc", "ltd", "limited", "gmbh", "ag", "sa", "sas", "srl",
    "bv", "pty", "plc", "corp", "company", "official", "shop", "store", "online", "brand", "brands", "group",
    "beauty", "skin", "skincare", "care", "cosmetics", "cosmetic", "makeup", "hair", "haircare", "labs", "lab",
    "naturals", "natural", "organics", "organic", "collection", "studio", "studios", "home", "health", "wellness",
    "nutrition", "apparel", "clothing", "fashion", "jewelry", "jewellery", "usa", "us", "uk", "eu", "global",
    "international", "world", "team", "products", "supply", "supplies",
}
_TLD_TAIL = re.compile(r"\.(com|co|net|org|shop|store|us|uk|in|cl|de|fr|it|es|ch|au|ca|nl|io|eu|me|co\.uk|com\.au)$")


def _plain(text: Any) -> str:
    text = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode()
    return text.lower()


def _host(website: Optional[str]) -> str:
    raw = str(website or "").strip()
    if not raw:
        return ""
    if "//" not in raw:
        raw = "https://" + raw
    host = (urlparse(raw).hostname or "").lower()
    host = re.sub(r"^(www|shop|store|us|uk|en)\.", "", host)
    while True:
        cut = _TLD_TAIL.sub("", host)
        if cut == host:
            break
        host = cut
    return re.sub(r"[^a-z0-9]", "", host.split(".")[-1] if host else "")


def tokens(name: Any) -> List[str]:
    """Distinctive words of a brand name ('Liquid Salad by Liquid Plus' -> liquid, salad, plus)."""
    name = re.sub(r"\.(com|co|net|shop)\b", " ", _plain(name))
    return [w for w in re.findall(r"[a-z0-9]+", name) if len(w) >= 3 and w not in GENERIC]


def name_matches_site(name: Any, website: Optional[str] = None, description: Any = None,
                      email: Optional[str] = None) -> bool:
    """True when the name plausibly belongs to the site (or there's nothing to compare against)."""
    key = re.sub(r"[^a-z0-9]", "", re.sub(r"\.(com|co|net|shop)\b", "", _plain(name)))
    hosts = [h for h in (_host(website), _host("https://" + str(email).split("@")[-1]) if email and "@" in str(email)
                         else "") if h]
    words = tokens(name)
    if not key or not hosts:
        return True
    for host in hosts:
        if len(key) >= 3 and (key in host or (len(host) >= 4 and host in key) or key[:5] in host):
            return True
        if any(w in host for w in words):
            return True
        # "Bring Your Own Skin" -> byoskincare.com, "Shades By Shan" -> sbscosmetics.com
        letters = [w[0] for w in re.findall(r"[a-z0-9]+", _plain(name)) if w not in ("com", "co")]
        if len(letters) >= 3 and "".join(letters) in host:
            return True
    desc = " " + re.sub(r"[^a-z0-9]+", " ", _plain(description)[:400]) + " "
    if desc.strip():
        if len(key) >= 4 and key in desc.replace(" ", ""):
            return True
        if any(f" {w} " in desc for w in words if len(w) >= 4):
            return True
    return False


def mismatch_reason(brand: Dict[str, Any]) -> Optional[str]:
    """'name: "SHEIN" doesn't match masonhome.in' or None. Pure."""
    if name_matches_site(brand.get("brand_name"), brand.get("website"), brand.get("description"),
                         brand.get("contact_email")):
        return None
    host = (urlparse(str(brand.get("website") or "") if "//" in str(brand.get("website") or "")
                     else "https://" + str(brand.get("website") or "")).hostname or "").replace("www.", "")
    return f"name: \"{brand.get('brand_name')}\" doesn't match {host or 'its website'}"
