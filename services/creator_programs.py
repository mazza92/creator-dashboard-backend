"""Creator programs (Creator Ads), first deploy Dec 2026: a brand starts a program from a creator's portfolio.

Only demand is measured in this release. A program is saved as 'draft' once the brand gives its details and contact
(step 1), and 'pending_review' when submitted; the founder gets an email on submit. Nothing is sent to creators and
no brand account is created: the team reviews programs by hand (GET /api/admin/creator-programs).

The website scan (lookup) fills brand details: Atlas (pr_brands) when we know the brand, else the site's Shopify
store (name, socials, country, product catalogue with images), else the page itself (title, description, logo).
Only public hostnames are fetched.
"""
from __future__ import annotations

import ipaddress
import json
import re
import secrets
import socket
from html import escape
from typing import Any, Dict, List, Optional

from psycopg2.extras import Json, RealDictCursor

STAGES = ("draft", "pending_review", "approved", "rejected")
MODELS = ("spend", "sales")
RATE_MIN, RATE_MAX = 1, 50
MAX_INVITES = 12
EVENTS = ("open", "scan", "details", "earn", "submit", "invite")

DDL = """
CREATE TABLE IF NOT EXISTS creator_programs (
    id SERIAL PRIMARY KEY,
    token TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL DEFAULT 'draft',
    stage TEXT NOT NULL DEFAULT 'details',
    creator_id INTEGER,
    creator_username TEXT,
    website TEXT,
    brand JSONB NOT NULL DEFAULT '{}'::jsonb,
    featured_products JSONB NOT NULL DEFAULT '[]'::jsonb,
    countries JSONB NOT NULL DEFAULT '[]'::jsonb,
    model TEXT,
    rate NUMERIC(5,2),
    brief TEXT,
    must_haves JSONB NOT NULL DEFAULT '[]'::jsonb,
    platforms JSONB NOT NULL DEFAULT '[]'::jsonb,
    contact_name TEXT,
    email TEXT,
    invites JSONB NOT NULL DEFAULT '[]'::jsonb,
    ref TEXT,
    cta TEXT,
    ip TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    submitted_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS creator_programs_status ON creator_programs (status, created_at DESC);
CREATE TABLE IF NOT EXISTS creator_program_events (
    id BIGSERIAL PRIMARY KEY,
    creator_username TEXT,
    event TEXT NOT NULL,
    cta TEXT,
    program_id INTEGER,
    ip TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS creator_program_events_ip ON creator_program_events (ip, created_at DESC);
ALTER TABLE creator_programs ENABLE ROW LEVEL SECURITY;
ALTER TABLE creator_program_events ENABLE ROW LEVEL SECURITY;
"""
_READY = False


class ProgramError(Exception):
    def __init__(self, message: str, code: str = "INVALID", status: int = 400):
        super().__init__(message)
        self.code, self.status = code, status


def ensure_table(conn) -> None:
    global _READY
    if _READY:
        return
    cur = conn.cursor()
    cur.execute(DDL)
    conn.commit()
    _READY = True


# ---------------------------------------------------------------- pure helpers (tested)

_HOST = re.compile(r"^(?=.{4,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}$")


def clean_site(raw: Any) -> str:
    """'https://www.GlossyPops.com/shop?x' -> 'glossypops.com'; '' when it isn't a public-looking hostname."""
    text = str(raw or "").strip().lower()
    text = re.sub(r"^[a-z]+://", "", text).split("/")[0].split("?")[0].split("#")[0].split("@")[-1].split(":")[0]
    text = re.sub(r"^www\.", "", text).strip(".")
    if not _HOST.match(text) or text.endswith((".local", ".internal", ".localhost")):
        return ""
    return text


def _handle(raw: Any) -> str:
    text = str(raw or "").strip()
    m = re.search(r"(?:instagram\.com|tiktok\.com)/@?([A-Za-z0-9_.]{2,30})", text)
    text = m.group(1) if m else text.lstrip("@")
    text = re.sub(r"[^A-Za-z0-9_.]", "", text)[:30]
    return f"@{text}" if text else ""


def _text(raw: Any, limit: int) -> str:
    return " ".join(str(raw or "").split())[:limit]


def _list(raw: Any, limit: int, item_limit: int = 60) -> List[str]:
    if not isinstance(raw, (list, tuple)):
        return []
    out = []
    for x in raw:
        t = _text(x, item_limit)
        if t and t not in out:
            out.append(t)
    return out[:limit]


def clean_brand(raw: Any) -> Dict[str, str]:
    b = raw if isinstance(raw, dict) else {}
    logo = str(b.get("logo_url") or "").strip()
    return {"name": _text(b.get("name"), 120), "category": _text(b.get("category"), 40),
            "description": _text(b.get("description"), 400), "instagram": _handle(b.get("instagram")),
            "tiktok": _handle(b.get("tiktok")), "logo_url": logo[:500] if logo.startswith("https://") else ""}


def clean_fields(body: Dict[str, Any]) -> Dict[str, Any]:
    """Everything the brand typed, validated. Raises ProgramError on what can't be saved."""
    from services import brand_workspace as ws

    site = clean_site(body.get("website"))
    if not site:
        raise ProgramError("Add your brand's website (like yourbrand.com).", "WEBSITE")
    email = ws.clean_email(body.get("email"))
    if not email:
        raise ProgramError("Add your work email.", "EMAIL")
    if ws.is_free_mail(email):
        raise ProgramError("Use your brand's work email (like you@yourbrand.com).", "NOT_A_BRAND")
    name = _text(body.get("contact_name"), 80)
    if not name:
        raise ProgramError("Add your name.", "NAME")
    model = body.get("model") if body.get("model") in MODELS else "spend"
    try:
        rate = float(body.get("rate") or 10)
    except (TypeError, ValueError):
        rate = 10.0
    rate = min(max(rate, RATE_MIN), RATE_MAX)
    return {
        "website": site, "email": email, "contact_name": name, "brand": clean_brand(body.get("brand")),
        "featured_products": _list(body.get("featured_products"), 3, 120)
        or ([_text(body.get("product"), 120)] if _text(body.get("product"), 120) else []),
        "countries": _list(body.get("countries"), 8, 30), "model": model, "rate": rate,
        "brief": _text(body.get("brief"), 600), "must_haves": _list(body.get("must_haves"), 8, 40),
        "platforms": _list(body.get("platforms"), 4, 20),
        "creator_username": _text(str(body.get("creator") or "").lstrip("@"), 60).lower() or None,
        "ref": _text(body.get("ref"), 60), "cta": _text(body.get("cta"), 60),
    }


def founder_email_for(p: Dict[str, Any]):
    """(subject, html) for a submitted program. Pure."""
    b = p.get("brand") or {}
    brand = b.get("name") or p.get("website") or "A brand"
    creator = f"@{p['creator_username']}" if p.get("creator_username") else "no creator"
    unit = "of ad spend" if p.get("model") == "spend" else "of sales"
    subject = f"New creator program: {brand} -> {creator} ({float(p.get('rate') or 0):g}% {unit})"
    rows = [("Brand", f"{brand} ({p.get('website')})"), ("Category", b.get("category")),
            ("About", b.get("description")), ("Socials", " · ".join(x for x in (b.get("instagram"), b.get("tiktok")) if x)),
            ("Contact", f"{p.get('contact_name')} <{p.get('email')}>"), ("Creator", creator),
            ("Products", ", ".join(p.get("featured_products") or [])),
            ("Commission", f"{float(p.get('rate') or 0):g}% {unit}"), ("Ads on", ", ".join(p.get("platforms") or [])),
            ("Sells in", ", ".join(p.get("countries") or [])), ("Brief", p.get("brief")),
            ("Must-haves", ", ".join(p.get("must_haves") or [])),
            ("Extra creators", ", ".join(p.get("invites") or [])), ("Came from", p.get("cta"))]
    html = ("<table style=\"font-family:Arial,sans-serif;font-size:14px;border-collapse:collapse\">"
            + "".join(f"<tr><td style=\"padding:4px 12px 4px 0;color:#666;vertical-align:top\">{escape(k)}</td>"
                      f"<td style=\"padding:4px 0\">{escape(str(v))}</td></tr>" for k, v in rows if v)
            + f"</table><p style=\"font-size:12px;color:#888\">Program #{p.get('id')} · pending review</p>")
    return subject, html


# ---------------------------------------------------------------- store

def _row(conn, token: str) -> Optional[Dict[str, Any]]:
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("SELECT * FROM creator_programs WHERE token = %s", (str(token or "")[:80],))
    r = cur.fetchone()
    return dict(r) if r else None


def _creator_id(conn, username: Optional[str]) -> Optional[int]:
    if not username:
        return None
    cur = conn.cursor()
    try:  # the program is saved even if the creator can't be resolved
        cur.execute("SAVEPOINT program_creator")
        cur.execute("SELECT id FROM creators WHERE LOWER(username) = %s OR LOWER(kit_slug) = %s LIMIT 1", (username, username))
        r = cur.fetchone()
        cur.execute("RELEASE SAVEPOINT program_creator")
    except Exception:  # noqa: BLE001
        cur.execute("ROLLBACK TO SAVEPOINT program_creator")
        return None
    return int(r[0] if not isinstance(r, dict) else r["id"]) if r else None


def save(conn, body: Dict[str, Any], ip: str = "", mailer=None) -> Dict[str, Any]:
    """Create or update a program. body.stage: 'details' (step 1) | 'earn' (step 2) | 'submit' (step 3)."""
    ensure_table(conn)
    f = clean_fields(body)
    stage = body.get("stage") if body.get("stage") in ("details", "earn", "submit") else "details"
    existing = _row(conn, body.get("token")) if body.get("token") else None
    if existing and existing["status"] not in ("draft", "pending_review"):
        raise ProgramError("This program was already reviewed. Start a new one from the creator's page.", "CLOSED", 409)
    status = "pending_review" if stage == "submit" else (existing["status"] if existing else "draft")
    cols = dict(f, stage=stage, status=status, creator_id=_creator_id(conn, f["creator_username"]))
    jsonb = ("brand", "featured_products", "countries", "must_haves", "platforms")
    vals = {k: (Json(v) if k in jsonb else v) for k, v in cols.items()}
    cur = conn.cursor()
    if existing:
        sets = ", ".join(f"{k} = %({k})s" for k in vals)
        cur.execute(f"""UPDATE creator_programs SET {sets}, updated_at = NOW(),
                            submitted_at = CASE WHEN %(status)s = 'pending_review' THEN COALESCE(submitted_at, NOW())
                                                ELSE submitted_at END
                        WHERE id = %(id)s""", {**vals, "id": existing["id"]})
        pid, token = existing["id"], existing["token"]
    else:
        token = secrets.token_urlsafe(24)
        vals.update(token=token, ip=str(ip or "")[:64])
        keys = list(vals)
        cur.execute(f"""INSERT INTO creator_programs ({', '.join(keys)}, submitted_at)
                        VALUES ({', '.join('%(' + k + ')s' for k in keys)},
                                CASE WHEN %(status)s = 'pending_review' THEN NOW() END) RETURNING id""", vals)
        r = cur.fetchone()
        pid = int(r[0] if not isinstance(r, dict) else r["id"])
    conn.commit()
    log_event(conn, f["creator_username"], stage, f["cta"], pid, ip)
    if stage == "submit" and (not existing or not existing.get("submitted_at")):
        alert(conn, token, mailer=mailer)
    return {"id": pid, "token": token, "status": status}


def add_invites(conn, token: str, handles: Any) -> Dict[str, Any]:
    ensure_table(conn)
    row = _row(conn, token)
    if not row:
        raise ProgramError("Program not found.", "NOT_FOUND", 404)
    picked = [h if h.startswith("@") else f"@{h}" for h in (_handle(x) for x in (handles or [])) if h][:MAX_INVITES]
    merged = list(dict.fromkeys(list(row.get("invites") or []) + picked))[:MAX_INVITES]
    conn.cursor().execute("UPDATE creator_programs SET invites = %s, updated_at = NOW() WHERE id = %s",
                          (Json(merged), row["id"]))
    conn.commit()
    log_event(conn, row.get("creator_username"), "invite", row.get("cta"), row["id"])
    return {"invites": merged}


def recent_events(conn, ip: str, event: str, minutes: int = 60) -> int:
    """How many times this IP did this in the last minutes (rate limits for the public endpoints)."""
    ensure_table(conn)
    cur = conn.cursor()
    cur.execute("""SELECT COUNT(*) FROM creator_program_events
                   WHERE ip = %s AND event = %s AND created_at > NOW() - make_interval(mins => %s)""",
                (str(ip or "")[:64], event, int(minutes)))
    r = cur.fetchone()
    return int(r[0] if not isinstance(r, dict) else list(r.values())[0])


def log_event(conn, creator: Optional[str], event: str, cta: Optional[str] = None,
              program_id: Optional[int] = None, ip: str = "") -> None:
    """Funnel event (open, scan, details, earn, submit, invite). Never raises."""
    if event not in EVENTS:
        return
    try:
        ensure_table(conn)
        conn.cursor().execute("""INSERT INTO creator_program_events (creator_username, event, cta, program_id, ip)
                                 VALUES (%s, %s, %s, %s, %s)""",
                              (_text(str(creator or "").lstrip("@"), 60).lower() or None, event, _text(cta, 60) or None,
                               program_id, str(ip or "")[:64] or None))
        conn.commit()
    except Exception as err:  # noqa: BLE001
        print(f"[creator-programs] event skipped: {err}")
        conn.rollback()


def alert(conn, token: str, mailer=None) -> None:
    """Founder email for a submitted program. Never raises."""
    try:
        from services.pro_delivery_watch import founder_email
        row = _row(conn, token)
        if not row:
            return
        subject, html = founder_email_for(row)
        if mailer:
            mailer(founder_email(), subject, html)
            return
        from services.resend_mail import send_resend_email
        send_resend_email(founder_email(), subject, html, tags=[{"name": "type", "value": "creator_program"}],
                          reply_to=row.get("email"))
    except Exception as err:  # noqa: BLE001
        print(f"[creator-programs] founder alert skipped: {type(err).__name__}: {err}")


def admin_list(conn, limit: int = 100) -> Dict[str, Any]:
    ensure_table(conn)
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("""SELECT id, status, stage, creator_username, website, brand, featured_products, countries, model, rate,
                          brief, must_haves, platforms, contact_name, email, invites, cta, created_at, submitted_at
                   FROM creator_programs ORDER BY COALESCE(submitted_at, created_at) DESC LIMIT %s""", (int(limit),))
    programs = [dict(r) for r in cur.fetchall()]
    cur.execute("""SELECT event, COUNT(*) AS n, COUNT(DISTINCT creator_username) AS creators
                   FROM creator_program_events WHERE created_at > NOW() - INTERVAL '30 days' GROUP BY 1""")
    funnel = {r["event"]: {"count": int(r["n"]), "creators": int(r["creators"])} for r in cur.fetchall()}
    clicks: Dict[str, int] = {}
    try:  # portfolio button clicks (hero / block / footer), logged by /api/portfolio/interaction
        cur.execute("SAVEPOINT program_clicks")
        cur.execute("""SELECT target_value, COUNT(*) AS n FROM kit_interactions
                       WHERE interaction_type = 'program_click' AND created_at > NOW() - INTERVAL '30 days'
                       GROUP BY 1""")
        clicks = {r["target_value"] or "unknown": int(r["n"]) for r in cur.fetchall()}
        cur.execute("RELEASE SAVEPOINT program_clicks")
    except Exception:  # noqa: BLE001
        cur.execute("ROLLBACK TO SAVEPOINT program_clicks")
    return {"programs": programs, "funnel_30d": funnel, "portfolio_clicks_30d": clicks}


# ---------------------------------------------------------------- website scan

def public_host(host: str) -> bool:
    """True when every address the hostname resolves to is a public one (no SSRF to private ranges)."""
    try:
        infos = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    except OSError:
        return False
    addrs = {i[4][0] for i in infos}
    if not addrs:
        return False
    for a in addrs:
        ip = ipaddress.ip_address(a.split("%")[0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
            return False
    return True


def _from_atlas(conn, site: str) -> Optional[Dict[str, Any]]:
    from services.atlas.identity import find_existing

    bid = find_existing(conn, None, f"https://{site}")
    if not bid:
        return None
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("""SELECT brand_name, logo_url, category, description, instagram_handle, tiktok_handle, regions
                   FROM pr_brands WHERE id = %s""", (bid,))
    r = cur.fetchone()
    if not r:
        return None
    return {"name": r["brand_name"] or "", "logo_url": r["logo_url"] or "", "category": (r["category"] or "").title(),
            "description": r["description"] or "", "instagram": _handle(r["instagram_handle"]),
            "tiktok": _handle(r["tiktok_handle"]), "source": "atlas"}


def products_from_json(products: List[Dict[str, Any]], limit: int = 6) -> List[Dict[str, str]]:
    """Shopify /products.json -> [{title, price, image}]. Pure."""
    out = []
    for p in products or []:
        title = _text(p.get("title"), 80)
        if not title:
            continue
        images = p.get("images") or []
        img = (images[0].get("src") if images and isinstance(images[0], dict) else "") or ""
        price = ""
        for v in (p.get("variants") or [])[:1]:
            try:
                amount = float(v.get('price'))
                price = f"${amount:,.0f}" if amount > 0 else ""
            except (TypeError, ValueError):
                price = ""
        out.append({"title": title, "price": price, "image": img if img.startswith("https://") else ""})
        if len(out) >= limit:
            break
    return out


COUNTRY_LABEL = {"US": "US", "GB": "UK", "CA": "Canada", "AU": "Australia"}


def lookup(conn, raw_site: str) -> Dict[str, Any]:
    site = clean_site(raw_site)
    if not site:
        raise ProgramError("Add your brand's website (like yourbrand.com).", "WEBSITE")
    out: Dict[str, Any] = {"website": site}
    atlas = _from_atlas(conn, site)
    if atlas:
        out.update({k: v for k, v in atlas.items() if v})
    if not public_host(site):
        return out
    from services.atlas import shopify_source as sh
    session = sh._session()
    home = sh._get(session, f"https://{site}/", 8)
    html = home.text if home is not None else ""
    rec = None
    try:
        rec = sh.inspect(site, session=session)
    except Exception as err:  # noqa: BLE001
        print(f"[creator-programs] shopify inspect failed for {site}: {err}")
    if rec:
        for k, v in (("name", rec.get("name")), ("description", rec.get("description")), ("logo_url", rec.get("logo")),
                     ("instagram", _handle(rec.get("instagram"))), ("tiktok", _handle(rec.get("tiktok")))):
            if v and not out.get(k):
                out[k] = v
        if rec.get("country") in COUNTRY_LABEL:
            out["country"] = COUNTRY_LABEL[rec["country"]]
        elif rec.get("country") in sh.MARKETS:
            out["country"] = "Europe"
        if rec.get("niche") and not out.get("category"):
            out["category"] = {"food": "Food & drink", "baby": "Baby & kids", "hair": "Haircare",
                               "accessories": "Fashion", "shoes": "Fashion"}.get(rec["niche"], rec["niche"].title())
        r = sh._get(session, f"https://{site}/products.json?limit=12", 8)
        try:
            out["products"] = products_from_json((r.json().get("products") or []) if r is not None else [])
        except ValueError:
            out["products"] = []
        out.setdefault("source", "shopify")
    if not out.get("name") or not out.get("logo_url"):
        if not out.get("name"):
            m = re.search(r'<meta[^>]+property=["\']og:site_name["\'][^>]+content=["\']([^"\']{2,80})', html, re.I) \
                or re.search(r"<title>([^<]{2,80})</title>", html, re.I)
            if m:
                out["name"] = re.split(r"\s[|\-–—]\s", m.group(1).strip())[0]
        if not out.get("description"):
            m = re.search(r'<meta[^>]+name=["\']description["\'][^>]+content=["\']([^"\']{10,300})', html, re.I)
            if m:
                out["description"] = m.group(1).strip()
        if not out.get("logo_url"):
            out["logo_url"] = sh.logo_from_html(html) or ""
            if out["logo_url"].startswith("/"):
                out["logo_url"] = f"https://{site}{out['logo_url']}"
        out.setdefault("source", "page")
    if not out.get("source") == "atlas" or not out.get("logo_url"):
        out["logo_url"] = best_logo(site, out.get("logo_url"))
    apply_ai(out, ai_profile(site, html, out.get("products")))
    out["description"] = _text(out.get("description"), 300)
    return out


def ai_profile(site: str, html: str, products: Optional[List[Dict[str, Any]]]) -> Optional[Dict[str, Any]]:
    """Gemini reads the site (services.brand_program_scanner). Dec 18 2026: copying the page's meta description and
    a keyword category gave 'Film headshot telling about your UGC journey' / 'Tech' for newcollab.co."""
    try:
        from services import brand_program_scanner as scanner
        return scanner.scan(scanner.evidence(site, html=html or None, products=products))
    except Exception as err:  # noqa: BLE001
        print(f"[creator-programs] AI scan failed for {site}: {err}")
        return None


def apply_ai(out: Dict[str, Any], prof: Optional[Dict[str, Any]]) -> None:
    """Gemini's read wins over scraped guesses for name, category and description; handles and markets only fill
    blanks; its product names pre-fill the product field when the store gave no catalogue. Pure."""
    if not prof:
        return
    from services.brand_program_scanner import CATEGORIES
    if prof.get("name"):
        out["name"] = _text(prof["name"], 120)
    if prof.get("is_consumer_brand") is False:
        out["category"] = "Other"
    elif prof.get("category") in CATEGORIES and prof.get("category_confidence") in ("high", "medium"):
        out["category"] = prof["category"]
    if prof.get("description"):
        out["description"] = _text(prof["description"], 300)
    for key in ("instagram", "tiktok"):
        if not out.get(key) and prof.get(key):
            out[key] = _handle(prof[key])
    markets = [m for m in (prof.get("markets") or []) if m]
    if markets and not out.get("country"):
        out["country"] = markets[0]
    names = [_text(p, 80) for p in (prof.get("products") or []) if _text(p, 80)]
    if names and not out.get("products"):
        out["hero_product"] = names[0]
    out["ai"] = True


def best_logo(site: str, scraped: Optional[str]) -> str:
    """The brand's logo service result (same as Atlas: unavatar / logo.dev) beats an og:image picked off the page,
    which is often a promo banner (Glossier's popup, Dec 2026). Always https: browsers block http images here."""
    try:
        from services.brand_image_scraper import logo_from_domain
        logo = logo_from_domain(f"https://{site}") or ""
    except Exception:  # noqa: BLE001
        logo = ""
    if not logo or "google.com/s2/favicons" in logo:
        logo = scraped or logo or ""
    if logo.startswith("//"):
        logo = "https:" + logo
    return "https://" + logo[len("http://"):] if logo.startswith("http://") else logo


def similar(conn, username: str, limit: int = 6) -> List[Dict[str, Any]]:
    """Creators like this one with a published portfolio (services.creator_directory_search), not themself."""
    from services.creator_directory_search import search_creators

    handle = _text(str(username or "").lstrip("@"), 60).lower()
    cur = conn.cursor(cursor_factory=RealDictCursor)
    try:
        cur.execute("""SELECT c.creator_niches, c.kit_slug, u.country FROM creators c JOIN users u ON u.id = c.user_id
                       WHERE LOWER(c.username) = %s OR LOWER(c.kit_slug) = %s LIMIT 1""", (handle, handle))
        r = cur.fetchone() or {}
    except Exception as err:  # noqa: BLE001
        print(f"[creator-programs] creator lookup failed: {err}")
        conn.rollback()
        return []
    niches = r.get("creator_niches") or []
    if isinstance(niches, str):
        try:
            niches = json.loads(niches)
        except ValueError:
            niches = [n.strip() for n in niches.split(",")]
    niche = next((str(n) for n in niches if n), "beauty")
    params = {"niche": niche, "limit": 12}
    if r.get("country"):
        params["country"] = r["country"]
    try:
        res = search_creators(params, conn=conn, media=True)
    except Exception as err:  # noqa: BLE001
        print(f"[creator-programs] similar search failed: {err}")
        conn.rollback()
        return []
    own = {f"@{handle}", f"@{str(r.get('kit_slug') or '').lower()}"}
    out = [c for c in (res.get("creators") or []) if c.get("handle") and c["handle"].lower() not in own]
    return out[:limit]
