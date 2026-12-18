"""Atlas source: Shopify brands from the Tranco top-1M websites (Dec 2026).

Shopify stores publish most of what a directory card needs, for free: /meta.json (name, description, country),
the homepage (logo, Instagram / TikTok / YouTube links), /products.json (hero product, prices, product types),
and the contact / policy pages (a brand inbox). A Dec 15 test on 4,000 random sites ranked 20k-400k found 110
Shopify stores (2.75%); 92-99% had a logo, Instagram, products and an email, and 105 of 110 were new to us.

Each run takes the next slice of the Tranco list (a cursor in atlas_shopify_scan), skips sites we already have,
checks the rest for Shopify, enriches the stores, keeps the ones that look like a real consumer brand (enough
products, updated this year, an Instagram, a consumer niche), and submits them to Atlas intake as source
'shopify'. Intake dedupes and stores drafts; brand_autopublish does the AI category / profile, the quality gate
and contact verification. Nothing here publishes or verifies.
"""
from __future__ import annotations

import concurrent.futures as cf
import io
import json
import re
import statistics
import time
import zipfile
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

TRANCO_URL = "https://tranco-list.eu/top-1m.csv.zip"
START_RANK = 1000          # the very top is platforms and media, not brands
BATCH = 400                # sites checked per run
BUDGET_S = 230             # stay inside the 300 s function limit
MAX_CREATED_PER_DAY = 150  # keeps the review / profile / verification queue steady
WORKERS = 12
UA = "Mozilla/5.0 (compatible; NewcollabBrandDirectory/1.0; +https://newcollab.co)"

DDL = """
CREATE TABLE IF NOT EXISTS atlas_shopify_scan (
    id INTEGER PRIMARY KEY DEFAULT 1,
    next_rank INTEGER NOT NULL DEFAULT %d,
    checked INTEGER NOT NULL DEFAULT 0,
    shopify INTEGER NOT NULL DEFAULT 0,
    submitted INTEGER NOT NULL DEFAULT 0,
    created INTEGER NOT NULL DEFAULT 0,
    last_run_at TIMESTAMPTZ,
    last_stats JSONB
);
INSERT INTO atlas_shopify_scan (id) VALUES (1) ON CONFLICT (id) DO NOTHING;
""" % START_RANK

EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
IMG_EXT = re.compile(r"\.(png|jpe?g|gif|webp|svg)$", re.I)
# Policy pages are where the inbox is, but also where privacy / legal addresses live: never pitch those.
NOT_A_PITCH_INBOX = re.compile(r"^[a-z._-]*(privacy|legal|gdpr|dpo|dataprotection|compliance|unsubscribe|abuse|"
                               r"accessibility|copyright|dmca)[a-z._-]*$")
SOCIAL = {
    "instagram": r"instagram\.com/([A-Za-z0-9_.]{2,30})",
    "tiktok": r"tiktok\.com/@([A-Za-z0-9_.]{2,30})",
}
SKIP_HANDLES = {"p", "reel", "reels", "explore", "accounts", "share", "sharer", "shopify", "tr", "plugins", "dialog",
                "stories", "tv", "direct"}
# Consumer niches creators pitch. A store must clearly sell one of these to be submitted; Atlas' AI profile then
# sets the real category.
NICHES = {
    "beauty": r"skin|serum|cream|lotion|cleanser|makeup|lipstick|lip |mascara|lash|brow|nail|beauty|cosmetic|fragrance|perfume|spf|sunscreen|moistur",
    "hair": r"hair|shampoo|conditioner|scalp",
    "fashion": r"dress|shirt|t-shirt|hoodie|jacket|pants|jeans|skirt|apparel|clothing|sweater|legging|swim|bikini|lingerie|bra\b",
    "accessories": r"jewel|necklace|earring|bracelet|handbag|wallet|sunglass|\bhat\b|\bbelt\b|\bbag\b",
    "shoes": r"shoe|sneaker|boot|sandal|heels",
    "wellness": r"supplement|vitamin|protein|collagen|gumm|wellness|probiotic|electrolyte",
    "fitness": r"gym|fitness|yoga|workout|activewear|athletic",
    "home": r"candle|decor|kitchen|bedding|towel|\bmug\b|cookware|blanket|diffuser",
    "food": r"snack|coffee|chocolate|sauce|spice|tea\b|drink|beverage|candy",
    "baby": r"baby|toddler|infant|nursery",
    "pets": r"\bdog\b|\bcat\b|\bpets?\b",
}
# Dec 18 2026 quality review: the first 153 Shopify drafts included Pakistani and South African chains and giant
# retailers (Toys"R"Us, Bodybuilding.com, Vera Bradley) that never answer a creator. Only stores selling in the
# markets our creators live in are kept, and only below the busiest sites on the web.
# meta.json country (ISO 3166-1 alpha-2) -> the label pr_brands.regions already uses.
MARKETS = {"US": "US", "GB": "UK", "CA": "Canada", "AU": "Australia", "NZ": "New Zealand", "IE": "Ireland",
           "FR": "Europe", "DE": "Europe", "NL": "Europe", "BE": "Europe", "LU": "Europe", "ES": "Europe",
           "IT": "Europe", "PT": "Europe", "AT": "Europe", "CH": "Europe", "SE": "Europe", "DK": "Europe",
           "NO": "Europe", "FI": "Europe", "PL": "Europe"}
# Tranco rank: sites above this are household-name retailers (Toys"R"Us, evo, Bodybuilding.com sit around
# 5k-20k). They have agencies and in-house teams and don't answer creator pitches.
BIG_RANK = 20_000
NOT_A_BRAND = re.compile(r"wholesale|distribut|fastener|industrial|spare parts|auto parts|stamps|vape|e-?liquid|cbd|"
                         r"firearm|ammo|knife|knives|dispensary|liquor|wine|beer|tobacco|casino|bookstore", re.I)


WEB_RANK_DDL = "ALTER TABLE pr_brands ADD COLUMN IF NOT EXISTS web_rank INTEGER"


def ensure_table(conn) -> None:
    from services.db_ddl import ensure_columns
    cur = conn.cursor()
    cur.execute(DDL)
    ensure_columns(cur, WEB_RANK_DDL)  # looks the column up first: no pr_brands lock when it exists
    conn.commit()


# ---------------------------------------------------------------- pure helpers (tested)

def socials_from_html(html: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for kind, pat in SOCIAL.items():
        for handle in re.findall(pat, html or "", re.I):
            if handle.lower().strip(".") not in SKIP_HANDLES:
                out[kind] = handle.strip(".")
                break
    return out


def logo_from_html(html: str) -> Optional[str]:
    for pat in (r'<img[^>]+class=["\'][^"\']*logo[^"\']*["\'][^>]+src=["\']([^"\']+)',
                r'<img[^>]+src=["\']([^"\']+)["\'][^>]+class=["\'][^"\']*logo',
                r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)',
                r'<link[^>]+rel=["\']apple-touch-icon["\'][^>]+href=["\']([^"\']+)'):
        m = re.search(pat, html or "", re.I)
        if m:
            url = m.group(1).strip()
            return ("https:" + url) if url.startswith("//") else url
    return None


def niche_of(text: str) -> Tuple[Optional[str], int]:
    blob = (text or "").lower()
    scores = {n: len(re.findall(p, blob)) for n, p in NICHES.items()}
    best = max(scores.items(), key=lambda x: x[1]) if scores else (None, 0)
    return (best[0], best[1]) if best[1] >= 3 else (None, best[1])


def pick_email(emails: List[str], domain: str) -> Optional[str]:
    """The best brand inbox, by Atlas' contact order, preferring the store's own domain. App vendors and agencies
    (support@gist-apps.com) lose to the brand's own address; junk never wins."""
    from services.atlas import contacts as C

    site = re.sub(r"^www\.", "", (domain or "").lower())
    root = ".".join(site.split(".")[-2:])
    ranked = []
    # Page text is often JSON-escaped ('\u003esupport@...'): drop the escape left on the front.
    for e in {re.sub(r"^(u003[ce]|u0026|x3e|3e)+", "", x.lower().strip(".")) for x in emails or []}:
        if IMG_EXT.search(e) or NOT_A_PITCH_INBOX.match(e.split("@", 1)[0]):
            continue
        kind, _why = C.classify(e)
        if kind in (C.JUNK, C.MISSING):
            continue
        own = e.rsplit("@", 1)[-1].endswith(root)
        ranked.append((0 if own else 1, C.ORDER.index(kind) if kind in C.ORDER else 99, e))
    ranked.sort()
    return ranked[0][2] if ranked else None


def products_facts(products: List[Dict[str, Any]]) -> Dict[str, Any]:
    prices, words, latest = [], [], None
    for p in products or []:
        tags = p.get("tags")
        words += [str(p.get("product_type") or ""), str(p.get("title") or ""),
                  " ".join(tags) if isinstance(tags, list) else str(tags or "")]
        for v in (p.get("variants") or [])[:1]:
            try:
                prices.append(float(v.get("price")))
            except (TypeError, ValueError):
                pass
        u = p.get("updated_at") or p.get("published_at")
        if u and (latest is None or u > latest):
            latest = u
    return {"count": len(products or []), "text": " ".join(words), "latest": latest,
            "price_median": round(statistics.median(prices), 2) if prices else None,
            "hero": (products[0].get("title") if products else None)}


def keep(rec: Dict[str, Any], now: Optional[datetime] = None) -> Tuple[bool, str]:
    """Does this store look like a consumer brand a creator could pitch? (ok, reason)."""
    now = now or datetime.now(timezone.utc)
    if rec.get("products", 0) < 5:
        return False, "fewer than 5 products"
    try:
        latest = datetime.fromisoformat(str(rec.get("latest") or "").replace("Z", "+00:00"))
        if (now - latest).days > 365:
            return False, "no product update this year"
    except ValueError:
        return False, "no product dates"
    if not rec.get("instagram"):
        return False, "no Instagram"
    if NOT_A_BRAND.search(" ".join(str(rec.get(k) or "") for k in ("name", "description", "text"))):
        return False, "not a consumer brand for creators"
    if not rec.get("niche"):
        return False, "no creator niche"
    market = market_problem(rec.get("country"))
    if market:
        return False, market
    if too_big(rec.get("rank")):
        return False, "large retailer (rarely answers creators)"
    return True, ""


def region_of(country: Optional[str]) -> Optional[str]:
    return MARKETS.get(str(country or "").strip().upper())


def market_problem(country: Optional[str]) -> Optional[str]:
    """None when the store sells in a target market. Pure."""
    code = str(country or "").strip().upper()
    if not code:
        return "store country unknown"
    if code not in MARKETS:
        return f"outside target markets ({code})"
    return None


def too_big(rank: Any) -> bool:
    try:
        return 0 < int(rank) < BIG_RANK
    except (TypeError, ValueError):
        return False


def to_intake(rec: Dict[str, Any]) -> Dict[str, Any]:
    site = rec["domain"]
    return {
        "brand_name": rec.get("name") or site, "website": f"https://{site}",
        "description": rec.get("description"), "hero_product": rec.get("hero"),
        "instagram_handle": rec.get("instagram"), "tiktok_handle": rec.get("tiktok"),
        "logo_url": rec.get("logo"), "contact_email": rec.get("email"),
        "source_ref": f"https://{site}", "idempotency_key": f"shopify:{site}",
        "regions": [region_of(rec.get("country"))] if region_of(rec.get("country")) else None,
        "web_rank": rec.get("rank"),
    }


# ---------------------------------------------------------------- network

def _session():
    import requests
    s = requests.Session()
    s.headers["User-Agent"] = UA
    return s


def _get(session, url: str, timeout: float = 8):
    try:
        r = session.get(url, timeout=timeout, allow_redirects=True)
        return r if r.status_code == 200 else None
    except Exception:  # noqa: BLE001
        return None


def tranco_text(fetch: Optional[Callable[[], bytes]] = None) -> str:
    raw = fetch() if fetch else _session().get(TRANCO_URL, timeout=60).content
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        return z.read(z.namelist()[0]).decode("utf-8", "ignore")


def ranks_for(text: str, domains: List[str]) -> Dict[str, int]:
    """Tranco rank of each domain (www. ignored); domains not in the list are left out. Pure."""
    want = {re.sub(r"^www\.", "", d.lower()) for d in domains if d}
    out: Dict[str, int] = {}
    if not want:
        return out
    for line in text.splitlines():
        rank_s, _, dom = line.partition(",")
        dom = re.sub(r"^www\.", "", dom.strip().lower())
        if dom in want and dom not in out:
            try:
                out[dom] = int(rank_s)
            except ValueError:
                continue
            if len(out) == len(want):
                break
    return out


def tranco_slice(start: int, size: int, fetch: Optional[Callable[[], bytes]] = None,
                 text: Optional[str] = None) -> List[Tuple[int, str]]:
    text = text if text is not None else tranco_text(fetch)
    out = []
    for line in text.splitlines():
        rank_s, _, dom = line.partition(",")
        try:
            rank = int(rank_s)
        except ValueError:
            continue
        if rank < start:
            continue
        if rank >= start + size:
            break
        out.append((rank, dom.strip().lower()))
    return out


def inspect(domain: str, session=None) -> Optional[Dict[str, Any]]:
    """None unless the site is a Shopify store; else everything we read from it."""
    s = session or _session()
    meta = _get(s, f"https://{domain}/meta.json", 6)
    if meta is None or "myshopify_domain" not in meta.text[:3000]:
        return None
    try:
        m = meta.json()
    except ValueError:
        return None
    home = _get(s, f"https://{domain}/")
    html = home.text if home is not None else ""
    desc = (m.get("description") or "").strip()
    if not desc:
        d = re.search(r'<meta[^>]+name=["\']description["\'][^>]+content=["\']([^"\']{10,400})', html, re.I)
        desc = d.group(1).strip() if d else ""
    pj = _get(s, f"https://{domain}/products.json?limit=60", 10)
    try:
        products = (pj.json().get("products") or []) if pj is not None else []
    except ValueError:
        products = []
    facts = products_facts(products)
    emails = set(EMAIL.findall(html))
    root = ".".join(re.sub(r"^www\.", "", domain.lower()).split(".")[-2:])

    def has_own(found):
        return any(e.lower().endswith("@" + root) or e.lower().endswith("." + root) for e in found)

    for path in ("/pages/contact", "/policies/refund-policy", "/policies/privacy-policy"):
        if has_own(emails):
            break
        r = _get(s, f"https://{domain}{path}", 6)
        if r is not None:
            emails |= set(EMAIL.findall(r.text))
    soc = socials_from_html(html)
    niche, _score = niche_of(f"{facts['text']} {desc}")
    return {
        "domain": domain, "name": (m.get("name") or "").strip() or None, "description": desc[:600] or None,
        "country": m.get("country"), "logo": logo_from_html(html), "instagram": soc.get("instagram"),
        "tiktok": soc.get("tiktok"), "products": facts["count"], "latest": facts["latest"], "hero": facts["hero"],
        "price_median": facts["price_median"], "text": facts["text"][:2000], "niche": niche,
        "email": pick_email(list(emails), domain),
    }


# ---------------------------------------------------------------- the run

BACKFILL_PER_RUN = 40


def _country(domain: str, session=None) -> Optional[str]:
    r = _get(session or _session(), f"https://{domain}/meta.json", 6)
    try:
        return (r.json().get("country") or None) if r is not None else None
    except ValueError:
        return None


def backfill_drafts(conn, text: str, limit: int = BACKFILL_PER_RUN,
                    country_fn: Optional[Callable[[str], Optional[str]]] = None) -> Dict[str, int]:
    """Shopify drafts stored before the market and size rules (Dec 18 2026) get their Tranco rank and market, so
    autopublish can apply the same rules to them. 0 means "looked, not in the list"; regions [] means "looked, no
    country"."""
    from psycopg2.extras import Json, RealDictCursor
    from services.atlas.identity import site_key

    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("""SELECT id, website, web_rank, regions FROM pr_brands
                   WHERE source = 'shopify' AND status = 'draft' AND (web_rank IS NULL OR regions IS NULL)
                   ORDER BY id LIMIT %s""", (limit,))
    rows = [dict(x) for x in cur.fetchall()]
    if not rows:
        return {"checked": 0}
    doms = {int(x["id"]): (site_key(x["website"]) or "") for x in rows}
    ranks = ranks_for(text, list(doms.values()))
    look = country_fn or _country
    done = 0
    for row in rows:
        bid, dom = int(row["id"]), doms[int(row["id"])]
        rank = row["web_rank"] if row["web_rank"] is not None else ranks.get(dom, 0)
        regions = row["regions"]
        if regions is None:
            label = region_of(look(dom)) if dom else None
            regions = [label] if label else []
        conn.cursor().execute("UPDATE pr_brands SET web_rank = %s, regions = %s, updated_at = NOW() WHERE id = %s",
                              (rank, Json(regions), bid))
        done += 1
    conn.commit()
    return {"checked": done}


def _state(conn) -> Dict[str, Any]:
    from psycopg2.extras import RealDictCursor
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("SELECT * FROM atlas_shopify_scan WHERE id = 1")
    return dict(cur.fetchone() or {"next_rank": START_RANK})


def _created_today(conn) -> int:
    cur = conn.cursor()
    cur.execute("""SELECT COUNT(*) FROM brand_sources WHERE source = 'shopify' AND outcome = 'created'
                   AND received_at >= date_trunc('day', NOW())""")
    row = cur.fetchone()
    return int(row[0] if not isinstance(row, dict) else list(row.values())[0])


def run(conn, *, batch: int = BATCH, budget_s: float = BUDGET_S, fetch_list: Optional[Callable[[], bytes]] = None,
        inspect_fn: Optional[Callable[[str], Optional[Dict[str, Any]]]] = None,
        submit_fn: Optional[Callable] = None) -> Dict[str, Any]:
    from services.atlas.identity import site_key
    from services.atlas.intake import ensure_table as ensure_intake, known_sites

    started = time.time()
    ensure_table(conn)
    ensure_intake(conn)
    state = _state(conn)
    room = MAX_CREATED_PER_DAY - _created_today(conn)
    if room <= 0:
        return {"skipped": "daily cap reached", "next_rank": state["next_rank"]}
    start = int(state.get("next_rank") or START_RANK)
    text = tranco_text(fetch_list)
    try:
        backfilled = backfill_drafts(conn, text)
    except Exception as err:  # noqa: BLE001 -- never stop the scan for the backfill
        conn.rollback()
        backfilled = {"error": f"{type(err).__name__}: {err}"[:200]}
    sites = tranco_slice(start, batch, text=text)
    if not sites:
        start, sites = START_RANK, tranco_slice(START_RANK, batch, text=text)  # list done: start over
    known = set(known_sites(conn))
    todo = [(r, d) for r, d in sites if (site_key(d) or d) not in known]
    look = inspect_fn or inspect
    found: List[Dict[str, Any]] = []
    checked = 0
    last_rank = start - 1
    ex = cf.ThreadPoolExecutor(WORKERS)
    futures = {ex.submit(look, d): (r, d) for r, d in todo}
    try:
        for fut in cf.as_completed(futures, timeout=max(1.0, budget_s - (time.time() - started))):
            r, _d = futures[fut]
            checked += 1
            last_rank = max(last_rank, r)
            try:
                rec = fut.result()
            except Exception:  # noqa: BLE001
                rec = None
            if rec:
                rec["rank"] = r
                found.append(rec)
    except cf.TimeoutError:
        pass  # out of time: what's done is kept, the rest of this slice is picked up next run
    finally:
        ex.shutdown(wait=False, cancel_futures=True)
    if submit_fn is None:
        from services.atlas.intake import submit as submit_fn
    reasons: Dict[str, int] = {}
    created = submitted = 0
    for rec in found:
        ok, why = keep(rec)
        if not ok:
            reasons[why] = reasons.get(why, 0) + 1
            continue
        if created >= room:
            reasons["daily cap"] = reasons.get("daily cap", 0) + 1
            continue
        res = submit_fn(conn, to_intake(rec), "shopify")
        conn.commit()
        submitted += 1
        if res.get("outcome") == "created":
            created += 1
    finished = len(futures) == checked
    next_rank = (start + batch) if finished else (last_rank + 1)
    stats = {"from_rank": start, "next_rank": next_rank, "sites": len(sites), "skipped_known": len(sites) - len(todo),
             "checked": checked, "shopify": len(found), "submitted": submitted, "created": created,
             "rejected": reasons, "backfilled": backfilled, "seconds": round(time.time() - started, 1)}
    cur = conn.cursor()
    cur.execute("""UPDATE atlas_shopify_scan SET next_rank = %s, checked = checked + %s, shopify = shopify + %s,
                       submitted = submitted + %s, created = created + %s, last_run_at = NOW(), last_stats = %s::jsonb
                   WHERE id = 1""", (next_rank, checked, len(found), submitted, created, json.dumps(stats)))
    conn.commit()
    return stats
