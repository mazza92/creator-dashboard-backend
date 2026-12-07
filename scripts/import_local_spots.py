"""Import local spots for the featured metros from Overture Maps places (open data, CDLA-Permissive-2.0).

    python scripts/import_local_spots.py --out /tmp/spots.jsonl            # write rows to a file
    python scripts/import_local_spots.py --db                              # upsert into DB_* from the environment
    python scripts/import_local_spots.py --metro london --per-category 400

Keeps independent businesses only (no chains), open, with a website or an email, best data first, capped per
category so every metro has a balanced set. Needs pyarrow (not a runtime dependency of the app).
"""
from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services.local_spots import CATEGORIES, METROS, map_category  # noqa: E402

RELEASE = os.getenv("OVERTURE_RELEASE", "2026-11-18.0")
BUCKET = "overturemaps-us-west-2"
# Bigger metros get deeper coverage so every neighbourhood has spots.
PER_CATEGORY = {"london": 900, "new_york": 900, "toronto": 600, "miami": 600, "edmonton": 400, "birmingham": 400}
COLUMNS = ["id", "names", "basic_category", "taxonomy", "websites", "emails", "socials", "phones", "brand",
           "addresses", "confidence", "operating_status", "bbox"]


def _first(xs):
    return xs[0] if xs else None


def _social(socials, host):
    for s in socials or []:
        if host in str(s):
            return s
    return None


def row_from(place: dict, metro: str) -> dict | None:
    if place.get("operating_status") in ("permanently_closed", "temporarily_closed"):
        return None
    if place.get("brand"):  # a chain location: not who local creators pitch
        return None
    tax = place.get("taxonomy") or {}
    cat = map_category(place.get("basic_category"), tax.get("primary"), tax.get("hierarchy"))
    if cat not in CATEGORIES:
        return None
    name = ((place.get("names") or {}).get("primary") or "").strip()
    if not name or len(name) > 120:
        return None
    website = _first(place.get("websites"))
    email = _first(place.get("emails"))
    if not website and not email:
        return None
    email = clean_email(email, website) if email and len(email) <= 120 else None
    addr = _first(place.get("addresses")) or {}
    bbox = place.get("bbox") or {}
    return {
        "source_id": place["id"], "name": name, "category": cat, "subtype": tax.get("primary"), "metro": metro,
        "locality": addr.get("locality"), "region": addr.get("region"), "country": addr.get("country"),
        "address": addr.get("freeform"), "postcode": addr.get("postcode"),
        "lat": (bbox["ymin"] + bbox["ymax"]) / 2, "lng": (bbox["xmin"] + bbox["xmax"]) / 2,
        "website": website[:500] if website else None, "email": email.lower() if email else None,
        "instagram": _social(place.get("socials"), "instagram.com"),
        "facebook": _social(place.get("socials"), "facebook.com"),
        "phone": _first(place.get("phones")), "confidence": round(float(place.get("confidence") or 0), 3),
    }


FREE_MAIL = {"gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.uk", "hotmail.com", "hotmail.co.uk", "outlook.com",
             "live.com", "icloud.com", "me.com", "aol.com", "btinternet.com", "rogers.com", "shaw.ca", "sympatico.ca",
             "bellnet.ca", "protonmail.com", "proton.me", "msn.com", "comcast.net", "verizon.net"}
BAD_LOCAL = ("noreply", "no-reply", "privacy", "legal", "careers", "jobs", "hr", "billing", "invoice", "orders",
             "affiliates", "affiliate", "comments", "webmaster", "abuse", "accounts", "investor", "press", "media")
CHAIN_REPEAT = 3  # the same name or website domain this many times in one metro: a chain


def _domain(url: str | None) -> str:
    from urllib.parse import urlparse
    if not url:
        return ""
    host = urlparse(url if "//" in url else "https://" + url).netloc.lower().split(":")[0]
    return host[4:] if host.startswith("www.") else host


def _root(host: str) -> str:
    parts = host.split(".")
    return ".".join(parts[-3:]) if len(parts) > 2 and parts[-2] in ("co", "com", "org", "net", "ac") else \
        ".".join(parts[-2:])


def clean_email(email: str | None, website: str | None) -> str | None:
    """Only an inbox that belongs to the spot: its own domain, or a personal inbox (many small spots use Gmail).
    Agencies', platforms' and role inboxes (affiliates@, privacy@) are dropped."""
    if not email or "@" not in email:
        return None
    local, dom = email.lower().rsplit("@", 1)
    if any(local == b or local.startswith(b + ".") for b in BAD_LOCAL):
        return None
    if dom in FREE_MAIL:
        return email.lower()
    site = _domain(website)
    if site and _root(dom) == _root(site):
        return email.lower()
    return None if site else email.lower()


def drop_chains(rows: list) -> list:
    from collections import Counter
    names = Counter(r["name"].lower() for r in rows)
    domains = Counter(_root(_domain(r["website"])) for r in rows if r["website"])
    return [r for r in rows if names[r["name"].lower()] < CHAIN_REPEAT
            and not (r["website"] and domains[_root(_domain(r["website"]))] >= CHAIN_REPEAT)]


def score(r: dict) -> float:
    return (2.0 if r["email"] else 0) + (1.0 if r["website"] else 0) + (0.5 if r["instagram"] else 0) + r["confidence"]


def fetch_metro(metro: str, per_category: int) -> list:
    import pyarrow.compute as pc
    import pyarrow.dataset as ds
    import pyarrow.fs as pfs

    fs = pfs.S3FileSystem(anonymous=True, region="us-west-2")
    data = ds.dataset(f"{BUCKET}/release/{RELEASE}/theme=places/type=place/", filesystem=fs, format="parquet")
    x0, y0, x1, y1 = METROS[metro]["bbox"]
    f = ((pc.field("bbox", "xmin") > x0) & (pc.field("bbox", "xmax") < x1)
         & (pc.field("bbox", "ymin") > y0) & (pc.field("bbox", "ymax") < y1))
    table = data.to_table(columns=COLUMNS, filter=f)
    rows = drop_chains([r for r in (row_from(p, metro) for p in table.to_pylist()) if r])
    out = []
    for cat in CATEGORIES:
        best = sorted((r for r in rows if r["category"] == cat), key=score, reverse=True)[:per_category]
        out.extend(best)
    print(f"[import] {metro}: {table.num_rows} places, {len(rows)} candidates, {len(out)} kept", file=sys.stderr)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--metro", action="append", help="metro key (default: all)")
    ap.add_argument("--per-category", type=int, default=0, help="cap per category (default: by metro size)")
    ap.add_argument("--out")
    ap.add_argument("--db", action="store_true")
    args = ap.parse_args()
    metros = args.metro or list(METROS)
    rows = [r for m in metros for r in fetch_metro(m, args.per_category or PER_CATEGORY.get(m, 400))]
    rows = drop_chains(rows)  # a name or domain in several metros (Urban Outfitters, Balenciaga) is a chain too
    if args.out:
        with open(args.out, "w") as fh:
            for r in rows:
                fh.write(json.dumps(r) + "\n")
    if args.db:
        import psycopg2

        from services.local_spots import ensure_schema, upsert_spots
        conn = psycopg2.connect(host=os.getenv("DB_HOST"), port=os.getenv("DB_PORT"), dbname=os.getenv("DB_NAME"),
                                user=os.getenv("DB_USER"), password=os.getenv("DB_PASSWORD") or None)
        ensure_schema(conn)
        for i in range(0, len(rows), 1000):
            upsert_spots(conn, rows[i:i + 1000])
        conn.close()
    print(f"[import] {len(rows)} spots", file=sys.stderr)


if __name__ == "__main__":
    main()
