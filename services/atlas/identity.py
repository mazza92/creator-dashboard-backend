"""Atlas identity: one brand, one row. Normalized site keys and names, duplicate clusters, find-before-insert.

Dec 2026 audit: no two published brands share a website host, but the same brand still exists several times under
spelling variants ("Cooki Haircare" / "Cookihaircare" / "Haircooki", "Beauty From Bees" / "Beautyfrombees") and
regional copies that write to the same inbox ("AKT London" / "AKT London (US)"). Each writer deduped its own way
(exact name, host with subdomains, slug only, or nothing), so the directory kept growing copies.

Rules (conservative: two real regional teams are never merged):
- same site key (host without www / regional or shop subdomain) AND (same inbox, or one of them has no inbox)
- same core name (region suffix and punctuation stripped) AND same inbox
"""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional
from urllib.parse import urlparse

_SUBDOMAINS = {"www", "us", "uk", "eu", "ca", "au", "nz", "de", "fr", "intl", "global", "en", "shop", "store",
               "row", "int", "m"}
_REGION_SUFFIX = re.compile(
    r"\s*(\((us|usa|uk|eu|ca|au|nz|row|global|intl|international|int)\)|\b(us|usa|uk|eu|ca|au|row|global|"
    r"intl|international)\b\.?)\s*$", re.I)


# Hosts many unrelated brands share (marketplaces, link-in-bio, store builders, socials): never an identity.
_SHARED_HOSTS = ("amazon.", "instagram.com", "tiktok.com", "facebook.com", "linktr.ee", "beacons.ai", "linkin.bio",
                 "etsy.com", "ebay.", "walmart.com", "target.com", "sephora.", "ulta.com", "youtube.com", "x.com",
                 "twitter.com", "pinterest.", "linkedin.com", "google.com", "bit.ly", "stan.store", "carrd.co")
_SHARED_SUFFIX = (".myshopify.com", ".wixsite.com", ".squarespace.com", ".bigcartel.com", ".square.site",
                  ".business.site", ".webflow.io", ".vercel.app", ".netlify.app", ".carrd.co", ".mystrikingly.com")


def site_key(url: Optional[str]) -> str:
    """'https://us.nakedsundays.com/x' -> 'nakedsundays.com'. Empty string when there's no usable host."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    if "://" not in raw:
        raw = "https://" + raw
    try:
        host = (urlparse(raw).hostname or "").lower().strip(".")
    except ValueError:
        return ""
    parts = host.split(".")
    while len(parts) > 2 and parts[0] in _SUBDOMAINS:
        parts = parts[1:]
    key = ".".join(parts) if "." in host else ""
    if key.endswith(_SHARED_SUFFIX) or any(key == h or key.startswith(h) for h in _SHARED_HOSTS):
        return ""
    return key


def core_name(name: Optional[str]) -> str:
    """'AKT London (US)' -> 'aktlondon', 'M·A·C Cosmetics' -> 'maccosmetics'."""
    s = str(name or "").strip()
    for _ in range(2):
        s = _REGION_SUFFIX.sub("", s).strip()
    return re.sub(r"[^a-z0-9]", "", s.lower())


def inbox(email: Optional[str]) -> str:
    e = str(email or "").strip().lower()
    return e if "@" in e else ""


def _score(row: Dict[str, Any]) -> tuple:
    """Which row of a duplicate cluster stays: published, most pitched, verified inbox, has a logo, oldest."""
    published = str(row.get("status") or "published") == "published"
    return (
        0 if published else 1,
        -int(row.get("pitches") or 0),
        0 if str(row.get("email_status") or "") in ("valid", "catch-all") else 1,
        0 if row.get("logo_url") else 1,
        int(row.get("id") or 0),
    )


def duplicate_map(rows: Iterable[Dict[str, Any]]) -> Dict[int, int]:
    """{duplicate_id: canonical_id} over every brand row. Pure."""
    rows = [r for r in rows if r.get("id")]
    parent = {int(r["id"]): int(r["id"]) for r in rows}

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)

    by_site: Dict[str, List[Dict[str, Any]]] = {}
    by_name_inbox: Dict[tuple, List[int]] = {}
    for r in rows:
        key = site_key(r.get("website"))
        if key:
            by_site.setdefault(key, []).append(r)
        cn, ib = core_name(r.get("brand_name")), inbox(r.get("contact_email"))
        if cn and ib:
            by_name_inbox.setdefault((cn, ib), []).append(int(r["id"]))
    for group in by_site.values():
        for i, a in enumerate(group):
            for b in group[i + 1:]:
                ia, ib_ = inbox(a.get("contact_email")), inbox(b.get("contact_email"))
                if ia == ib_ or not ia or not ib_:
                    union(int(a["id"]), int(b["id"]))
    for ids in by_name_inbox.values():
        for other in ids[1:]:
            union(ids[0], other)

    clusters: Dict[int, List[Dict[str, Any]]] = {}
    for r in rows:
        clusters.setdefault(find(int(r["id"])), []).append(r)
    out: Dict[int, int] = {}
    for members in clusters.values():
        if len(members) < 2:
            continue
        keep = min(members, key=_score)
        for m in members:
            if m is not keep:
                out[int(m["id"])] = int(keep["id"])
    return out


def find_existing(conn, name: Optional[str], website: Optional[str] = None,
                  tiktok_handle: Optional[str] = None) -> Optional[int]:
    """The brand already in the directory for this name / site / TikTok handle, before inserting a new one.
    Site key first (strongest), then TikTok handle, then core name. Never raises (None on error)."""
    key, cn = site_key(website), core_name(name)
    handle = str(tiktok_handle or "").strip().lstrip("@").lower()
    if not (key or cn or handle):
        return None
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT id, brand_name, website, tiktok_handle FROM pr_brands
            WHERE (%(key)s <> '' AND LOWER(website) LIKE '%%' || %(key)s || '%%')
               OR (%(handle)s <> '' AND LOWER(LTRIM(COALESCE(tiktok_handle, ''), '@')) = %(handle)s)
               OR (%(cn)s <> '' AND LOWER(REGEXP_REPLACE(brand_name, '[^a-zA-Z0-9]', '', 'g')) LIKE %(cn)s || '%%')
            ORDER BY CASE WHEN COALESCE(status, 'published') = 'published' THEN 0 ELSE 1 END, id
            LIMIT 25
            """,
            {"key": key, "handle": handle, "cn": cn},
        )
        rows = cur.fetchall() or []
    except Exception as err:  # noqa: BLE001
        print(f"[Atlas] find_existing skipped: {err}")
        try:
            conn.rollback()
        except Exception:
            pass
        return None
    cols = ("id", "brand_name", "website", "tiktok_handle")
    rows = [r if isinstance(r, dict) else dict(zip(cols, r)) for r in rows]
    for test in (
        lambda r: key and site_key(r.get("website")) == key,
        lambda r: handle and str(r.get("tiktok_handle") or "").strip().lstrip("@").lower() == handle,
        lambda r: cn and core_name(r.get("brand_name")) == cn,
    ):
        for r in rows:
            if test(r):
                return int(r["id"])
    return None
