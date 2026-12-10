"""Local pitching: independent spas, salons, restaurants, cafés, studios and boutiques near a creator.

Places come from Overture Maps (open data, CDLA-Permissive-2.0, so we can store them) and are imported per metro
(scripts/import_local_spots.py). A spot gets its real logo / photo and a contact email from its own website
(enrich(), run by /api/local/cron/enrich). When a creator pitches a spot it becomes a pr_brands row with
status 'local' (never shown in the directory or by Thanos, which only read 'published'), so the pitch outbox,
Gmail send, Tracker and follow-ups all work exactly as for brands.

Local pitches have their own allowance: FREE_LOCAL_PITCHES for free creators, on top of their brand picks.
"""
from __future__ import annotations

import math
import os
import re
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from psycopg2.extras import RealDictCursor

FREE_LOCAL_PITCHES = 3
DEFAULT_RADIUS_KM = 5.0
MAX_RADIUS_KM = 25.0
MIN_SPOTS_TO_PROMISE = 3  # fewer reachable spots than this: the tour offers "notify me" instead of an empty map

# Metros featured at launch: the biggest creator cities by shipping address (Dec 2026: Toronto area 21, London 12,
# Miami 10, New York 7, Edmonton 7, Birmingham 6). bbox = (min_lng, min_lat, max_lng, max_lat).
METROS: Dict[str, Dict[str, Any]] = {
    "toronto": {"name": "Toronto", "country": "CA", "bbox": (-79.80, 43.48, -79.10, 43.90)},
    "london": {"name": "London", "country": "GB", "bbox": (-0.55, 51.28, 0.30, 51.70)},
    "miami": {"name": "Miami", "country": "US", "bbox": (-80.45, 25.55, -80.10, 26.00)},
    "new_york": {"name": "New York", "country": "US", "bbox": (-74.10, 40.55, -73.70, 40.92)},
    "edmonton": {"name": "Edmonton", "country": "CA", "bbox": (-113.75, 53.38, -113.25, 53.68)},
    "birmingham": {"name": "Birmingham", "country": "GB", "bbox": (-2.05, 52.38, -1.70, 52.60)},
}

# Our categories, in the order the chips show them.
CATEGORIES = ("spa", "salon", "restaurant", "cafe", "fitness", "boutique")
CATEGORY_LABELS = {"spa": "Spas", "salon": "Salons", "restaurant": "Restaurants", "cafe": "Cafés",
                   "fitness": "Studios & gyms", "boutique": "Boutiques"}
# Creator niche -> the categories they see first.
NICHE_FIRST = {
    "beauty": ("spa", "salon"), "skincare": ("spa", "salon"), "makeup": ("salon", "spa"), "hair": ("salon",),
    "food": ("restaurant", "cafe"), "cooking": ("restaurant", "cafe"), "fitness": ("fitness", "spa"),
    "wellness": ("spa", "fitness"), "fashion": ("boutique", "salon"), "lifestyle": ("cafe", "restaurant", "spa"),
    "travel": ("restaurant", "cafe"), "home": ("boutique", "cafe"), "parenting": ("cafe", "restaurant"),
}

_SPA = {"spa", "day_spa", "medical_spa", "massage", "massage_therapy", "skin_care_and_makeup", "facial_spa",
        "sauna", "float_spa", "health_spa", "hot_spring_and_bath", "wellness_center"}
_SALON = {"beauty_salon", "hair_salon", "nail_salon", "barber", "eyelash_service", "eyebrow_service",
          "waxing_service", "hair_removal", "tanning_salon", "makeup_artist", "beauty_and_spa", "hair_stylist",
          "threading_service"}
_CAFE = {"coffee_shop", "cafe", "bakery", "smoothie_juice_bar", "juice_bar", "bubble_tea_shop", "dessert_shop",
         "ice_cream_shop", "tea_room", "donut_shop", "patisserie", "cupcake_shop", "creperie", "brunch_restaurant",
         "breakfast_and_brunch_restaurant", "acai_bowls"}
_FITNESS = {"gym", "yoga_studio", "pilates_studio", "dance_studio", "boxing_class", "cycling_studio",
            "climbing_gym", "crossfit_gym", "barre_studio", "fitness_studio", "martial_arts_school", "boxing_gym",
            "spin_class"}
_BOUTIQUE_BASIC = {"fashion_and_apparel_store", "jewelry_store", "fashion_accessories_store"}
_SKIP = {"childrens_clothing_store", "eyewear_store", "uniform_store", "tobacco_shop", "fast_food_restaurant",
         "butcher_shop", "convenience_store", "gas_station", "fitness_trainer", "life_coach"}


def map_category(basic: Optional[str], primary: Optional[str], hierarchy: Optional[List[str]] = None) -> Optional[str]:
    """Overture's basic_category / taxonomy -> one of CATEGORIES, or None (not a spot creators pitch)."""
    basic, primary = (basic or "").lower(), (primary or "").lower()
    tree = {h.lower() for h in (hierarchy or []) if h}
    if primary in _SKIP or basic in _SKIP:
        return None
    if primary in _SPA or basic == "wellness_service" or "spa" in primary.split("_"):
        return "spa"
    if primary in _SALON or "salon" in primary:
        return "salon"
    if primary in _FITNESS or basic in ("fitness_studio", "gym") or (
            basic == "sport_or_fitness_facility" and primary != "sport_or_fitness_facility"):
        return "fitness"
    if primary in _CAFE or basic in ("coffee_shop", "smoothie_juice_bar", "non_alcoholic_beverage_venue"):
        return "cafe"
    if basic in ("restaurant", "casual_eatery") or "restaurant" in primary:
        return "restaurant"
    if basic in _BOUTIQUE_BASIC or primary in _BOUTIQUE_BASIC or "boutique" in primary:
        return "boutique"
    if "beauty_and_spa" in tree:
        return "salon"
    return None


def subtype_label(primary: Optional[str]) -> str:
    """'thai_restaurant' -> 'Thai restaurant', 'pilates_studio' -> 'Pilates studio'."""
    p = str(primary or "").replace("_", " ").strip()
    return p[:1].upper() + p[1:] if p else ""


def metro_for(lng: float, lat: float) -> Optional[str]:
    for key, m in METROS.items():
        x0, y0, x1, y1 = m["bbox"]
        if x0 <= lng <= x1 and y0 <= lat <= y1:
            return key
    return None


def km_between(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def miles(km: float) -> float:
    return km * 0.621371


# ----- schema -----------------------------------------------------------------------------------------------------

_SCHEMA_READY = False
_NEEDED_COLUMNS = ("city", "city_lat", "city_lng", "local_metro", "local_tour_seen_at", "local_card_hidden_until",
                   "local_notify")


def schema_ready(conn) -> bool:
    """Cheap read: are the tables and columns there? (DDL takes a lock on creators, so never run it per request.)"""
    cur = conn.cursor()
    cur.execute("""SELECT to_regclass('local_spots') IS NOT NULL AND to_regclass('local_pitches') IS NOT NULL,
                          (SELECT COUNT(*) FROM information_schema.columns
                           WHERE table_name = 'creators' AND column_name = ANY(%s))""", (list(_NEEDED_COLUMNS),))
    tables, cols = cur.fetchone()
    return bool(tables) and int(cols) == len(_NEEDED_COLUMNS)


def ensure_schema(conn) -> None:
    """Create what's missing, once per process; a no-op read once it all exists."""
    global _SCHEMA_READY
    if _SCHEMA_READY:
        return
    if schema_ready(conn):
        conn.commit()
        _SCHEMA_READY = True
        return
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS local_spots (
            id SERIAL PRIMARY KEY,
            source_id TEXT UNIQUE NOT NULL,              -- Overture place id
            name TEXT NOT NULL,
            category TEXT NOT NULL,                      -- one of CATEGORIES
            subtype TEXT,                                -- Overture taxonomy primary ('thai_restaurant')
            metro TEXT NOT NULL,
            locality TEXT,
            region TEXT,
            country TEXT,
            address TEXT,
            postcode TEXT,
            lat DOUBLE PRECISION NOT NULL,
            lng DOUBLE PRECISION NOT NULL,
            website TEXT,
            email TEXT,                                  -- from the open data
            contact_email TEXT,                          -- the one we pitch (open data or found on their site)
            contact_source TEXT,
            instagram TEXT,
            facebook TEXT,
            phone TEXT,
            logo_url TEXT,
            image_url TEXT,
            confidence REAL,
            enriched_at TIMESTAMPTZ,
            brand_id INTEGER,                            -- pr_brands row once a creator pitches it
            pitched_count INTEGER NOT NULL DEFAULT 0,
            replied_count INTEGER NOT NULL DEFAULT 0,
            hidden BOOLEAN NOT NULL DEFAULT FALSE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS local_spots_geo ON local_spots (metro, lat, lng);
        CREATE INDEX IF NOT EXISTS local_spots_locality ON local_spots (lower(locality));
        CREATE INDEX IF NOT EXISTS local_spots_enrich ON local_spots (enriched_at) WHERE enriched_at IS NULL;
        CREATE INDEX IF NOT EXISTS local_spots_latlng ON local_spots (lat, lng) WHERE NOT hidden;
        ALTER TABLE creators ADD COLUMN IF NOT EXISTS city TEXT;
        ALTER TABLE creators ADD COLUMN IF NOT EXISTS city_lat DOUBLE PRECISION;
        ALTER TABLE creators ADD COLUMN IF NOT EXISTS city_lng DOUBLE PRECISION;
        ALTER TABLE creators ADD COLUMN IF NOT EXISTS local_metro TEXT;
        ALTER TABLE creators ADD COLUMN IF NOT EXISTS local_tour_seen_at TIMESTAMPTZ;
        ALTER TABLE creators ADD COLUMN IF NOT EXISTS local_card_hidden_until TIMESTAMPTZ;
        ALTER TABLE creators ADD COLUMN IF NOT EXISTS local_notify BOOLEAN;
    """)
    conn.commit()
    ensure_pitch_log(conn)


def upsert_spots(conn, rows: List[Dict[str, Any]]) -> int:
    """Import rows (from scripts/import_local_spots.py). Re-imports refresh the open-data fields and keep what we
    learned (contact, images, brand link)."""
    if not rows:
        return 0
    cols = ("source_id", "name", "category", "subtype", "metro", "locality", "region", "country", "address",
            "postcode", "lat", "lng", "website", "email", "instagram", "facebook", "phone", "confidence")
    cur = conn.cursor()
    from psycopg2.extras import execute_values
    execute_values(cur, f"""
        INSERT INTO local_spots ({", ".join(cols)}) VALUES %s
        ON CONFLICT (source_id) DO UPDATE SET
          name = EXCLUDED.name, category = EXCLUDED.category, subtype = EXCLUDED.subtype,
          locality = EXCLUDED.locality, address = EXCLUDED.address, website = EXCLUDED.website,
          email = COALESCE(EXCLUDED.email, local_spots.email), instagram = EXCLUDED.instagram,
          phone = EXCLUDED.phone, confidence = EXCLUDED.confidence, updated_at = NOW()
    """, [tuple(r.get(c) for c in cols) for r in rows])
    conn.commit()
    return len(rows)


BUNDLE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "local_spots.jsonl.gz")


def import_bundle(conn, path: str = BUNDLE, force: bool = False) -> int:
    """Load the spots shipped with the app (scripts/import_local_spots.py writes the file) once per file version.
    Runs from the enrich cron, so a deploy with a new file refreshes the table within 5 minutes."""
    import gzip
    import hashlib
    import json
    if not os.path.exists(path):
        return 0
    with open(path, "rb") as fh:
        raw = fh.read()
    version = hashlib.sha1(raw).hexdigest()
    cur = conn.cursor()
    cur.execute("CREATE TABLE IF NOT EXISTS local_meta (key TEXT PRIMARY KEY, value TEXT, updated_at TIMESTAMPTZ "
                "DEFAULT NOW())")
    cur.execute("SELECT value FROM local_meta WHERE key = 'bundle'")
    row = cur.fetchone()
    if row and row[0] == version and not force:
        conn.commit()
        return 0
    rows = [json.loads(line) for line in gzip.decompress(raw).decode().splitlines() if line.strip()]
    for i in range(0, len(rows), 2000):
        upsert_spots(conn, rows[i:i + 2000])
    cur = conn.cursor()
    cur.execute("""INSERT INTO local_meta (key, value) VALUES ('bundle', %s)
                   ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()""", (version,))
    conn.commit()
    return len(rows)


# ----- the creator's place ----------------------------------------------------------------------------------------

def creator_place(conn, creator_id: int) -> Dict[str, Any]:
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("""SELECT c.id, c.username, c.kit_slug, c.niche, c.creator_niches, c.country AS c_country,
                          u.country AS u_country, u.first_name, c.city, c.city_lat, c.city_lng, c.local_metro,
                          c.local_tour_seen_at, c.local_card_hidden_until, c.local_notify,
                          c.rates_reel, c.rates_tiktok, c.rates_photo, c.rates_gifted,
                          c.unlocks_tier, c.subscription_tier,
                          c.social_follower_count AS followers, c.social_platform AS platform,
                          to_jsonb(c) -> 'shipping_address' AS shipping_address
                   FROM creators c JOIN users u ON u.id = c.user_id WHERE c.id = %s""", (creator_id,))
    row = dict(cur.fetchone() or {})
    ship = row.get("shipping_address") if isinstance(row.get("shipping_address"), dict) else {}
    row["country"] = country_code(row.get("c_country") or row.get("u_country") or ship.get("country") or "")
    row["city_hint"] = str(ship.get("city") or "").strip()
    row["is_pro"] = any(str(row.get(k) or "").lower() == "pro" for k in ("unlocks_tier", "subscription_tier"))
    return row


_COUNTRY_NAMES = {"united states": "US", "usa": "US", "united states of america": "US", "us": "US",
                  "united kingdom": "GB", "uk": "GB", "great britain": "GB", "england": "GB", "gb": "GB",
                  "canada": "CA", "ca": "CA", "australia": "AU", "au": "AU", "france": "FR", "ireland": "IE",
                  "new zealand": "NZ", "germany": "DE", "spain": "ES", "italy": "IT"}


def country_code(value: Any) -> str:
    v = str(value or "").strip()
    if len(v) == 2 and v.isalpha():
        return v.upper()
    return _COUNTRY_NAMES.get(v.lower(), "")


# What people type for a metro we cover, beyond its name and its spots' localities.
ALIASES = {
    "nyc": "new_york", "manhattan": "new_york", "new york city": "new_york", "ny": "new_york",
    "gta": "toronto", "greater toronto": "toronto", "the 6ix": "toronto",
    "miami beach": "miami", "miami-dade": "miami", "south beach": "miami",
    "greater london": "london", "yeg": "edmonton", "brum": "birmingham",
}


def _fold(text: str) -> str:
    """'Montréal ' -> 'montreal': accents and case don't stop a match."""
    import unicodedata
    t = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode()
    return " ".join(t.lower().split())


_LOCALITY_CACHE: Dict[str, Any] = {}
LOCALITY_CACHE_SECONDS = 600


def _locality_rows(conn, country: str = "") -> List[Dict[str, Any]]:
    """Every locality with reachable spots: (locality, metro, country, spots, lat, lng). A few hundred rows, kept in
    memory for 10 minutes: every keystroke in the city field reads it."""
    import time
    hit = _LOCALITY_CACHE.get(country or "")
    if hit and time.time() - hit[0] < LOCALITY_CACHE_SECONDS:
        return hit[1]
    rows = _locality_rows_db(conn, country)
    _LOCALITY_CACHE[country or ""] = (time.time(), rows)
    return rows


def _locality_rows_db(conn, country: str = "") -> List[Dict[str, Any]]:
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("""SELECT locality, metro, MAX(country) AS country, COUNT(*) AS spots,
                          AVG(lat) AS lat, AVG(lng) AS lng
                   FROM local_spots
                   WHERE NOT hidden AND locality IS NOT NULL AND COALESCE(contact_email, email) IS NOT NULL
                     AND (%s = '' OR country = %s)
                   GROUP BY locality, metro HAVING COUNT(*) >= %s""",
                (country or "", country or "", MIN_SPOTS_TO_PROMISE))
    return [{"city": r["locality"], "area": METROS.get(r["metro"], {}).get("name", ""), "metro": r["metro"],
             "country": r["country"], "spots": int(r["spots"]), "lat": float(r["lat"]), "lng": float(r["lng"])}
            for r in cur.fetchall()]


def _metro_option(conn, key: str) -> Dict[str, Any]:
    m = METROS[key]
    x0, y0, x1, y1 = m["bbox"]
    return {"city": m["name"], "area": m["name"], "metro": key, "country": m["country"],
            "spots": metro_count(conn, key), "lat": (y0 + y1) / 2, "lng": (x0 + x1) / 2}


def live_metros(conn, country: str = "") -> List[Dict[str, Any]]:
    """The metros we cover (in this country first), biggest first: the 'live now' list."""
    out = [_metro_option(conn, k) for k in METROS]
    out = [o for o in out if o["spots"]]
    out.sort(key=lambda o: (o["country"] != country, -o["spots"]))
    return out


def city_suggestions(conn, query: str, country: str = "", limit: int = 6) -> List[Dict[str, Any]]:
    """'will' -> [{city: 'Williamsburg', area: 'New York', spots: 14}, ...]. Only places with reachable spots, so a
    creator can't pick an empty map. Matches any word's start, ignores accents, knows aliases ('NYC', 'GTA').
    An empty query gives the popular places (the metros, then the busiest neighbourhoods)."""
    q = _fold(query)[:60]
    rows = _locality_rows(conn, country)
    if not q:
        metros = [m for m in live_metros(conn, country) if not country or m["country"] == country]
        top = sorted((r for r in rows if _fold(r["city"]) != _fold(r["area"])), key=lambda r: -r["spots"])
        return (metros + top)[:limit]
    if len(q) < 2:
        return []

    def score(name: str) -> int:
        f = _fold(name)
        if f == q:
            return 0
        if f.startswith(q):
            return 1
        if any(w.startswith(q) for w in f.replace("-", " ").split()):
            return 2
        return 9
    found = []
    for key, m in METROS.items():
        if country and m["country"] != country:
            continue
        alias = [a for a, k in ALIASES.items() if k == key and (a == q or a.startswith(q))]
        sc = 0 if alias else score(m["name"])
        if sc < 9:
            found.append((sc, -1_000_000, _metro_option(conn, key)))
    for r in rows:
        sc = score(r["city"])
        if sc < 9 and not any(_fold(f[2]["city"]) == _fold(r["city"]) for f in found):
            found.append((sc, -r["spots"], r))
    found.sort(key=lambda f: (f[0], f[1]))
    return [f[2] for f in found if f[2]["spots"]][:limit]


def nearest_place(conn, lat: float, lng: float, max_km: float = 40.0) -> Optional[Dict[str, Any]]:
    """'Use my location': the closest neighbourhood we have spots in, if one is near enough."""
    best = None
    for r in _locality_rows(conn):
        d = km_between(lat, lng, r["lat"], r["lng"])
        if d <= max_km and (best is None or d < best[0]):
            best = (d, r)
    return {**best[1], "km": round(best[0], 1)} if best else None


def metro_count(conn, metro: str) -> int:
    cur = conn.cursor()
    cur.execute("SELECT COUNT(*) FROM local_spots WHERE metro = %s AND NOT hidden "
                "AND COALESCE(contact_email, email) IS NOT NULL", (metro,))
    return int(cur.fetchone()[0])


def save_location(conn, creator_id: int, *, country: str, city: str) -> Dict[str, Any]:
    """The tour's step 2. City is free text; when it's one we have spots in, the map centres on those spots."""
    country = country_code(country)
    city = " ".join(str(city or "").split())[:80]
    if not city:
        raise ValueError("Add your city.")
    typed = _fold(city.split(",")[0])
    match = None
    for s in city_suggestions(conn, typed, country, limit=10):
        if _fold(s["city"]) == typed or (ALIASES.get(typed) == s["metro"] and _fold(s["city"]) == _fold(s["area"])):
            match = s
            break
    cur = conn.cursor()
    cur.execute("""UPDATE creators SET city = %s, country = COALESCE(NULLIF(%s, ''), country),
                          city_lat = %s, city_lng = %s, local_metro = %s
                   WHERE id = %s""",
                (city, country, match["lat"] if match else None, match["lng"] if match else None,
                 match["metro"] if match else None, creator_id))
    conn.commit()
    return {"city": city, "country": country, "metro": match["metro"] if match else None, "covered": bool(match)}


def mark_tour_seen(conn, creator_id: int, notify: Optional[bool] = None) -> None:
    cur = conn.cursor()
    cur.execute("UPDATE creators SET local_tour_seen_at = COALESCE(local_tour_seen_at, NOW()), "
                "local_notify = COALESCE(%s, local_notify) WHERE id = %s", (notify, creator_id))
    conn.commit()


def hide_card(conn, creator_id: int, days: int = 14) -> None:
    cur = conn.cursor()
    cur.execute("UPDATE creators SET local_card_hidden_until = NOW() + (%s || ' days')::interval WHERE id = %s",
                (str(int(days)), creator_id))
    conn.commit()


# ----- search -----------------------------------------------------------------------------------------------------

def _niche_order(place: Dict[str, Any]) -> List[str]:
    raw = place.get("creator_niches") or place.get("niche") or ""
    text = " ".join(raw) if isinstance(raw, list) else str(raw)
    first: List[str] = []
    for word, cats in NICHE_FIRST.items():
        if word in text.lower():
            first += [c for c in cats if c not in first]
    return first + [c for c in CATEGORIES if c not in first]


def spot_card(row: Dict[str, Any], origin: Optional[tuple] = None) -> Dict[str, Any]:
    km = km_between(origin[0], origin[1], row["lat"], row["lng"]) if origin else None
    reach = row.get("contact_email") or row.get("email")
    ig = str(row.get("instagram") or "")
    return {
        "id": row["id"], "name": row["name"], "category": row["category"],
        "category_label": CATEGORY_LABELS.get(row["category"], ""), "subtype": subtype_label(row.get("subtype")),
        "locality": row.get("locality") or "", "address": row.get("address") or "",
        "lat": row["lat"], "lng": row["lng"],
        "distance_mi": round(miles(km), 1) if km is not None else None,
        "logo_url": row.get("logo_url"), "image_url": row.get("image_url"),
        "website": row.get("website"), "instagram": ig,
        "reachable": bool(reach), "email_hint": (reach.split("@")[0] + "@") if reach else "",
        "dm_only": not reach and bool(ig), "brand_id": row.get("brand_id"),
    }


def search(conn, place: Dict[str, Any], *, category: str = "", lat: Optional[float] = None,
           lng: Optional[float] = None, radius_km: float = DEFAULT_RADIUS_KM, limit: int = 40,
           with_images_only: bool = False) -> Dict[str, Any]:
    """Spots around the creator's city (or a point they moved the map to), nearest reachable ones with a real
    photo or logo first."""
    lat = lat if lat is not None else place.get("city_lat")
    lng = lng if lng is not None else place.get("city_lng")
    if lat is None or lng is None:
        return {"spots": [], "counts": {}, "center": None}
    radius_km = max(0.5, min(float(radius_km or DEFAULT_RADIUS_KM), MAX_RADIUS_KM))
    dlat = radius_km / 111.0
    dlng = radius_km / (111.0 * max(0.2, math.cos(math.radians(lat))))
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("""SELECT * FROM local_spots
                   WHERE NOT hidden AND lat BETWEEN %s AND %s AND lng BETWEEN %s AND %s
                     AND (COALESCE(contact_email, email) IS NOT NULL OR instagram IS NOT NULL)""",
                (lat - dlat, lat + dlat, lng - dlng, lng + dlng))
    rows = [dict(r) for r in cur.fetchall()]
    origin = (lat, lng)
    cards = []
    for r in rows:
        card = spot_card(r, origin)
        if card["distance_mi"] is not None and card["distance_mi"] > miles(radius_km):
            continue
        cards.append(card)
    counts: Dict[str, int] = {}
    for c in cards:
        if c["reachable"]:
            counts[c["category"]] = counts.get(c["category"], 0) + 1
    if category in CATEGORIES:
        cards = [c for c in cards if c["category"] == category]
    if with_images_only:
        cards = [c for c in cards if c["image_url"] or c["logo_url"]]
    order = {c: i for i, c in enumerate(_niche_order(place))}
    cards.sort(key=lambda c: (not c["reachable"], not (c["image_url"] or c["logo_url"]),
                              order.get(c["category"], 9) if not category else 0, c["distance_mi"] or 0))
    return {"spots": cards[:limit], "counts": counts, "center": {"lat": lat, "lng": lng},
            "radius_mi": round(miles(radius_km), 1)}


# ----- the free allowance -----------------------------------------------------------------------------------------

def pitches_used(conn, creator_id: int) -> int:
    cur = conn.cursor()
    try:
        cur.execute("""SELECT COUNT(*) FROM local_pitches WHERE creator_id = %s""", (creator_id,))
        return int(cur.fetchone()[0])
    except Exception:
        conn.rollback()
        return 0


def allowance(conn, place: Dict[str, Any]) -> Dict[str, Any]:
    if place.get("is_pro"):
        return {"pro": True, "free_left": None, "limit": None}
    used = pitches_used(conn, place["id"])
    return {"pro": False, "free_left": max(0, FREE_LOCAL_PITCHES - used), "limit": FREE_LOCAL_PITCHES, "used": used}


_PITCH_LOG_READY = False


def ensure_pitch_log(conn) -> None:
    global _PITCH_LOG_READY
    if _PITCH_LOG_READY:
        return
    cur = conn.cursor()
    cur.execute("""CREATE TABLE IF NOT EXISTS local_pitches (
                     id SERIAL PRIMARY KEY, creator_id INTEGER NOT NULL, spot_id INTEGER NOT NULL,
                     brand_id INTEGER, offer TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                     UNIQUE (creator_id, spot_id))""")
    conn.commit()
    _PITCH_LOG_READY = True


def record_pitch(conn, creator_id: int, spot: Dict[str, Any], brand_id: int, offer: str) -> bool:
    """One allowance use per spot: redrafting the same spot is free. True when this is a new spot."""
    ensure_pitch_log(conn)
    cur = conn.cursor()
    cur.execute("""INSERT INTO local_pitches (creator_id, spot_id, brand_id, offer) VALUES (%s, %s, %s, %s)
                   ON CONFLICT (creator_id, spot_id) DO NOTHING RETURNING id""",
                (creator_id, spot["id"], brand_id, offer))
    new = cur.fetchone() is not None
    if new:
        cur.execute("UPDATE local_spots SET pitched_count = pitched_count + 1 WHERE id = %s", (spot["id"],))
    conn.commit()
    return new


def already_pitched(conn, creator_id: int, spot_id: int) -> bool:
    ensure_pitch_log(conn)
    cur = conn.cursor()
    cur.execute("SELECT 1 FROM local_pitches WHERE creator_id = %s AND spot_id = %s", (creator_id, spot_id))
    return cur.fetchone() is not None


# ----- a spot becomes a (local) brand -----------------------------------------------------------------------------

def load_spot(conn, spot_id: int) -> Optional[Dict[str, Any]]:
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("SELECT * FROM local_spots WHERE id = %s AND NOT hidden", (int(spot_id),))
    row = cur.fetchone()
    return dict(row) if row else None


def _handle(url: str) -> str:
    m = re.search(r"instagram\.com/([A-Za-z0-9_.]+)", str(url or ""))
    return m.group(1) if m else ""


def promote(conn, spot: Dict[str, Any]) -> int:
    """The pr_brands row behind a local spot (created on first pitch). status 'local' keeps it out of the
    directory, Thanos and SEO pages, which only read 'published'. brand_name is unique: a second 'Sushi Palace'
    gets its neighbourhood."""
    if spot.get("brand_id"):
        return int(spot["brand_id"])
    cur = conn.cursor()
    email = spot.get("contact_email") or spot.get("email")
    where = spot.get("locality") or METROS.get(spot.get("metro") or "", {}).get("name") or ""
    desc = f"{subtype_label(spot.get('subtype')) or CATEGORY_LABELS.get(spot['category'], 'Local spot')}" \
           + (f" in {where}" if where else "")
    names = [spot["name"], f"{spot['name']} ({where})" if where else None, f"{spot['name']} (#{spot['id']})"]
    brand_id = None
    for name in [n for n in names if n]:
        cur.execute("""INSERT INTO pr_brands (brand_name, website, logo_url, cover_image_url, contact_email,
                                              instagram_handle, category, description, regions, status, source,
                                              created_at, updated_at, discovered_at, responses_received)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, 'local', 'local', NOW(), NOW(), NOW(), 0)
                       ON CONFLICT (brand_name) DO NOTHING RETURNING id""",
                    (name[:250], spot.get("website"), spot.get("logo_url"), spot.get("image_url"), email,
                     _handle(spot.get("instagram")) or None, CATEGORY_LABELS.get(spot["category"]), desc,
                     f'["{spot.get("country") or ""}"]'))
        got = cur.fetchone()
        if got:
            brand_id = int(got[0])
            break
    if not brand_id:
        raise RuntimeError("could not create the local brand row")
    cur.execute("UPDATE local_spots SET brand_id = %s, updated_at = NOW() WHERE id = %s", (brand_id, spot["id"]))
    conn.commit()
    spot["brand_id"] = brand_id
    return brand_id


# ----- enrichment: real logo, photo, contact ---------------------------------------------------------------------

def _is_generic_logo(url: Optional[str]) -> bool:
    return not url or "google.com/s2/favicons" in url


def enrich_one(spot: Dict[str, Any], *, images: Optional[Callable] = None,
               email_finder: Optional[Callable] = None) -> Dict[str, Any]:
    """{logo_url, image_url, contact_email, contact_source} from the spot's own website. Never raises."""
    out: Dict[str, Any] = {"logo_url": None, "image_url": None, "contact_email": None, "contact_source": None}
    site = spot.get("website") or ""
    if site:
        try:
            if images is None:
                from services.brand_image_scraper import scrape_brand_images as images
            got = images(site) or {}
            logo = got.get("logo_url")
            out["logo_url"] = None if _is_generic_logo(logo) else logo
            out["image_url"] = got.get("cover_image_url")
        except Exception as err:  # noqa: BLE001
            print(f"[local] images skipped for {spot.get('id')}: {err}")
    if spot.get("email"):
        out["contact_email"], out["contact_source"] = spot["email"].lower(), "open_data"
    elif site:
        try:
            if email_finder is None:
                from services.radar_contact import domain_of, website_email

                def email_finder(url):
                    return website_email(domain_of(url))
            found = email_finder(site)
            if found:
                out["contact_email"], out["contact_source"] = found.lower(), "website"
        except Exception as err:  # noqa: BLE001
            print(f"[local] email skipped for {spot.get('id')}: {err}")
    return out


ENRICH_BUDGET = 150  # seconds per batch: the cron is killed at 300s


def enrich_batch(conn, limit: int = 30, *, images: Optional[Callable] = None,
                 email_finder: Optional[Callable] = None, workers: int = 8,
                 budget: float = ENRICH_BUDGET) -> Dict[str, int]:
    """Next spots to enrich: metros with the most creators first, spots with a website, best data first.

    Dec 2026: one site that never finished loading held the whole batch, so every run hit the 300s limit, saved
    nothing and picked the same spots again (12k stuck for 11 hours). Now the batch has a time budget: what finished
    is saved, and a spot still loading is marked timed out (no photo, kept in search) so it stops blocking."""
    from concurrent.futures import ThreadPoolExecutor, wait
    cur = conn.cursor(cursor_factory=RealDictCursor)
    # Dec 10: a spot whose site froze the whole server (huge page + regex holding the GIL) was picked again every
    # run, since nothing got saved. Spots are now marked 'trying' before the work; a run that finds them still
    # 'trying' an hour later gives up on them (no photo, kept in search) instead of retrying forever.
    cur.execute("""UPDATE local_spots SET enriched_at = NOW(), updated_at = NOW(),
                          contact_source = CASE WHEN email IS NOT NULL THEN 'open_data' ELSE 'timeout' END,
                          contact_email = COALESCE(contact_email, LOWER(email))
                   WHERE enriched_at IS NULL AND contact_source = 'trying' AND updated_at < NOW() - INTERVAL '1 hour'""")
    conn.commit()
    cur.execute("""SELECT s.* FROM local_spots s
                   LEFT JOIN (SELECT local_metro, COUNT(*) AS n FROM creators WHERE local_metro IS NOT NULL
                              GROUP BY local_metro) d ON d.local_metro = s.metro
                   WHERE s.enriched_at IS NULL AND NOT s.hidden AND s.website IS NOT NULL
                     AND s.contact_source IS DISTINCT FROM 'trying'
                   ORDER BY COALESCE(d.n, 0) DESC, (s.email IS NOT NULL) DESC, s.confidence DESC NULLS LAST
                   LIMIT %s""", (int(limit),))
    spots = [dict(r) for r in cur.fetchall()]
    stats = {"enriched": 0, "with_image": 0, "with_email": 0, "timed_out": 0}
    if not spots:
        return stats
    cur.execute("UPDATE local_spots SET contact_source = 'trying', updated_at = NOW() WHERE id = ANY(%s)",
                ([s["id"] for s in spots],))
    conn.commit()
    pool = ThreadPoolExecutor(max_workers=max(1, workers))
    futures = {pool.submit(enrich_one, s, images=images, email_finder=email_finder): s for s in spots}
    done, _ = wait(futures, timeout=budget)
    pool.shutdown(wait=False, cancel_futures=True)
    up = conn.cursor()
    for fut, spot in futures.items():
        if fut in done:
            res = fut.result()
        else:
            stats["timed_out"] += 1
            email = (spot.get("email") or "").lower() or None
            res = {"logo_url": None, "image_url": None, "contact_email": email,
                   "contact_source": "open_data" if email else "timeout"}
        up.execute("""UPDATE local_spots SET logo_url = %s, image_url = %s,
                             contact_email = COALESCE(%s, contact_email),
                             contact_source = COALESCE(%s, NULLIF(contact_source, 'trying')),
                             enriched_at = NOW(), updated_at = NOW() WHERE id = %s""",
                   (res["logo_url"], res["image_url"], res["contact_email"], res["contact_source"], spot["id"]))
        stats["enriched"] += 1
        stats["with_image"] += int(bool(res["image_url"] or res["logo_url"]))
        stats["with_email"] += int(bool(res["contact_email"]))
    conn.commit()
    return stats


def resolve_place(conn, place: Dict[str, Any]) -> Dict[str, Any]:
    """A city saved without coordinates (typed before the picker, or set on another screen, e.g. 'Jersey city'):
    match it to a covered neighbourhood once, by each part of what they wrote, and remember it."""
    if not place.get("city") or place.get("city_lat") is not None:
        return place
    for part in [p for p in str(place["city"]).split(",") if p.strip()]:
        typed = _fold(part)
        for s in city_suggestions(conn, typed, place.get("country") or "", limit=10):
            if _fold(s["city"]) == typed or (ALIASES.get(typed) == s["metro"] and _fold(s["city"]) == _fold(s["area"])):
                cur = conn.cursor()
                cur.execute("UPDATE creators SET city_lat = %s, city_lng = %s, local_metro = %s WHERE id = %s",
                            (s["lat"], s["lng"], s["metro"], place["id"]))
                conn.commit()
                return {**place, "city_lat": s["lat"], "city_lng": s["lng"], "local_metro": s["metro"]}
    return place


def summary(conn, place: Dict[str, Any], now: Optional[datetime] = None) -> Dict[str, Any]:
    """What the Matches page needs: whether to show the welcome tour, the local card and its preview."""
    now = now or datetime.now(timezone.utc)
    place = resolve_place(conn, place)
    hidden_until = place.get("local_card_hidden_until")
    has_city = bool(place.get("city"))
    found = search(conn, place, limit=6, with_images_only=True) if place.get("city_lat") is not None else \
        {"spots": [], "counts": {}}
    reachable = sum(found["counts"].values())
    card_hidden = bool(hidden_until and hidden_until > now)
    return {
        "tour": not place.get("local_tour_seen_at"),
        "city": place.get("city") or "", "country": place.get("country") or "",
        "city_hint": place.get("city_hint") or "", "covered": bool(place.get("local_metro")),
        "metros": [m["name"] for m in METROS.values()],
        "counts": found["counts"], "reachable": reachable,
        "preview": found["spots"][:4],
        "card": (not card_hidden) and (not has_city or reachable >= MIN_SPOTS_TO_PROMISE),
        **allowance(conn, place),
    }
