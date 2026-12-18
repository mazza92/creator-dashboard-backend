"""Rewrite thin brand descriptions from the brand's own website (Dec 2026).

707 published brand pages had a one-line, templated description ("X makes clean skincare for conscious
consumers"). Google dropped many such pages from its index as low value. This job reads each brand's homepage
(title, meta / Open Graph description, JSON-LD description, headings and first paragraphs) and has Gemini write
2-3 plain sentences using ONLY that text: what the brand sells, its standout products or ingredients, and who it's
for. No superlatives, no claims the site doesn't make. A rewrite that fails the checks is skipped, never stored.

Runs from the /api/public/cron/brand-descriptions cron (rewrite_batch), a few brands per run; the old text is kept in description_prev and
description_rewritten_at is the brand page's content date for the sitemap.
"""
from __future__ import annotations

import json
import re
from typing import Any, Callable, Dict, List, Optional, Tuple

from psycopg2.extras import RealDictCursor

THIN = 120              # descriptions shorter than this are rewritten
MIN_LEN, MAX_LEN = 180, 480
MAX_SOURCE = 3000       # characters of site text sent to the model
RETRY_DAYS = 30         # a brand whose site gave nothing usable is retried after this

BANNED = re.compile(
    r"(?i)\b(best|#1|number one|leading|world'?s|revolutionary|game[- ]chang\w*|unparalleled|unmatched|"
    r"cutting[- ]edge|ultimate|perfect|guaranteed|cure[sd]?|miracle|life[- ]chang\w*)\b")
STOP = set("""a an and are as at be by for from has have in is it its of on or our that the their this to was
were will with you your we us more all can make makes made new sells sell offers offer brand brands products
product range line lines creates create known based designs designed including include includes such also like
uses use using its they them who which while into""".split())

SYSTEM = (
    "You write the 'About' paragraph for a brand's profile page on a directory for UGC creators. "
    "Use ONLY facts stated in the SOURCE text from the brand's own website. Write 2-3 plain sentences "
    "(180-450 characters): what the brand sells, one or two specific products, ingredients or materials the source "
    "names, and who it is for. Third person, present tense, start with the brand name. No marketing hype, no "
    "superlatives (best, leading, #1, world's), no health or medical claims, no prices, no discounts, no URLs. "
    "If the source does not say what the brand sells, return {\"description\": \"\"}. "
    "Return JSON: {\"description\": \"...\"}."
)


_COLUMNS_READY = False


def ensure_columns(conn) -> None:
    """Adds the columns once; a cheap check after that (ALTER TABLE locks pr_brands)."""
    global _COLUMNS_READY
    if _COLUMNS_READY:
        return
    cur = conn.cursor()
    cur.execute("""SELECT COUNT(*) FROM information_schema.columns WHERE table_name = 'pr_brands'
                   AND column_name IN ('description_prev', 'description_rewritten_at', 'description_rewrite_tried_at')""")
    if int(cur.fetchone()[0]) == 3:
        conn.commit()
        _COLUMNS_READY = True
        return
    from services.db_ddl import ensure_columns
    ensure_columns(cur, """ALTER TABLE pr_brands ADD COLUMN IF NOT EXISTS description_prev TEXT;
                   ALTER TABLE pr_brands ADD COLUMN IF NOT EXISTS description_rewritten_at TIMESTAMPTZ;
                   ALTER TABLE pr_brands ADD COLUMN IF NOT EXISTS description_rewrite_tried_at TIMESTAMPTZ;""")
    conn.commit()
    _COLUMNS_READY = True


def site_text(html: str) -> str:
    """The brand's own words: title, meta / OG / JSON-LD descriptions, headings, first paragraphs."""
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html or "", "html.parser")
    parts: List[str] = []
    if soup.title and soup.title.string:
        parts.append(soup.title.string)
    for attrs in ({"name": "description"}, {"property": "og:description"}, {"name": "twitter:description"},
                  {"property": "og:title"}):
        tag = soup.find("meta", attrs=attrs)
        if tag and tag.get("content"):
            parts.append(tag["content"])
    for script in soup.find_all("script", type="application/ld+json")[:5]:
        try:
            data = json.loads(script.string or "")
        except (TypeError, ValueError):
            continue
        for item in data if isinstance(data, list) else [data]:
            if isinstance(item, dict) and isinstance(item.get("description"), str):
                parts.append(item["description"])
    for tag in soup(["script", "style", "nav", "footer", "header", "noscript", "form"]):
        tag.decompose()
    for tag in soup.find_all(["h1", "h2", "p"])[:40]:
        text = " ".join(tag.get_text(" ").split())
        if 20 <= len(text) <= 400:
            parts.append(text)
    seen, out = set(), []
    for p in parts:
        p = " ".join(str(p).split())
        if p and p.lower() not in seen:
            seen.add(p.lower())
            out.append(p)
    return " | ".join(out)[:MAX_SOURCE]


def _words(text: str) -> set:
    return {w for w in re.findall(r"[a-z][a-z'-]{2,}", (text or "").lower()) if w not in STOP}


def check(description: str, brand_name: str, source: str) -> List[str]:
    """Why this rewrite can't be stored. Empty = good."""
    d = " ".join(str(description or "").split())
    issues = []
    if not (MIN_LEN <= len(d) <= MAX_LEN):
        issues.append("length")
    if BANNED.search(d):
        issues.append("hype")
    if re.search(r"https?://|www\.|@|\$\d|\d+%", d):
        issues.append("url_or_price")
    first = re.sub(r"[^a-z0-9]", "", (brand_name or "").lower())[:6]
    if first and first not in re.sub(r"[^a-z0-9]", "", d.lower()[:80]):
        issues.append("no_brand_name")
    # Grounding: most of the description's content words must appear in the site's own text.
    words = _words(d) - _words(brand_name)
    if words:
        grounded = len(words & _words(source)) / len(words)
        if grounded < 0.6:
            issues.append("not_grounded")
    return issues


def rewrite_one(brand: Dict[str, Any], *, fetch: Optional[Callable] = None,
                llm: Optional[Callable] = None) -> Tuple[Optional[str], str]:
    """(description, reason): a grounded rewrite, or None and why not."""
    if fetch is None:
        from services.brand_image_scraper import _fetch_homepage as fetch
    if llm is None:
        from services.pitch_writer import gemini_json as llm
    html, _url = fetch(brand.get("website") or "")
    if not html:
        return None, "site_unreachable"
    source = site_text(html)
    if len(source) < 120:
        return None, "site_thin"
    user = (f"BRAND: {brand.get('brand_name')}\nCATEGORY: {brand.get('category') or ''}\n"
            f"SOURCE (the brand's website):\n{source}")
    out = llm(SYSTEM, user, max_tokens=300) or {}
    desc = " ".join(str(out.get("description") or "").split())
    if not desc:
        return None, "model_declined"
    issues = check(desc, brand.get("brand_name") or "", source)
    if issues:
        return None, "failed_" + "+".join(issues)
    return desc, "ok"


def rewrite_batch(conn, limit: int = 12, *, fetch=None, llm=None, workers: int = 6) -> Dict[str, Any]:
    """Next thin published brands (not tried in RETRY_DAYS), rewritten in parallel; stored only when they pass."""
    from concurrent.futures import ThreadPoolExecutor
    ensure_columns(conn)
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("""SELECT id, brand_name, category, website, description FROM pr_brands
                   WHERE status = 'published' AND COALESCE(website, '') <> ''
                     AND length(COALESCE(description, '')) < %s AND description_rewritten_at IS NULL
                     AND (description_rewrite_tried_at IS NULL
                          OR description_rewrite_tried_at < NOW() - (%s || ' days')::interval)
                   ORDER BY id LIMIT %s""", (THIN, str(RETRY_DAYS), int(limit)))
    brands = [dict(r) for r in cur.fetchall()]
    if not brands:
        return {"tried": 0, "rewritten": 0, "reasons": {}}
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        results = list(pool.map(lambda b: rewrite_one(b, fetch=fetch, llm=llm), brands))
    reasons: Dict[str, int] = {}
    done = 0
    up = conn.cursor()
    for b, (desc, why) in zip(brands, results):
        reasons[why] = reasons.get(why, 0) + 1
        if desc:
            up.execute("""UPDATE pr_brands SET description_prev = description, description = %s,
                                 description_rewritten_at = NOW(), description_rewrite_tried_at = NOW()
                          WHERE id = %s""", (desc, b["id"]))
            done += 1
        else:
            up.execute("UPDATE pr_brands SET description_rewrite_tried_at = NOW() WHERE id = %s", (b["id"],))
    conn.commit()
    return {"tried": len(brands), "rewritten": done, "reasons": reasons}
