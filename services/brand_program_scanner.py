"""Brand program scanner: Gemini reads a brand's website and fills the Creator Ads program card (Dec 2026).

Dedicated to /for-brands/program (services.creator_programs.lookup), separate from the Atlas profiler. Evidence:
the homepage's visible text, title / meta / og tags, social links found on the page and store products when the
caller has them; sites that render in JavaScript (little text in the HTML) are read through Jina's reader. Gemini
answers against a fixed JSON schema and is told to use only what the evidence shows. Never raises: None on failure.
"""
from __future__ import annotations

import json
import os
import re
from html import unescape
from typing import Any, Dict, List, Optional

import requests

MODEL = os.getenv("BRAND_SCAN_MODEL", "gemini-2.5-flash")
CATEGORIES = ["Beauty", "Skincare", "Haircare", "Fashion", "Wellness", "Fitness", "Food & drink", "Home",
              "Baby & kids", "Pets", "Tech", "Other"]
MARKETS = ["US", "UK", "Canada", "Australia", "Europe"]
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
       "Chrome/124.0 Safari/537.36")
THIN_TEXT = 400        # below this many characters of visible text, read the rendered page with Jina
TEXT_LIMIT = 6000

SCHEMA: Dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "name": {"type": "STRING"},
        "is_consumer_brand": {"type": "BOOLEAN"},
        "category": {"type": "STRING", "enum": CATEGORIES},
        "category_confidence": {"type": "STRING", "enum": ["high", "medium", "low"]},
        "description": {"type": "STRING"},
        "instagram": {"type": "STRING", "nullable": True},
        "tiktok": {"type": "STRING", "nullable": True},
        "products": {"type": "ARRAY", "items": {"type": "STRING"}},
        "markets": {"type": "ARRAY", "items": {"type": "STRING", "enum": MARKETS}},
    },
    "required": ["name", "is_consumer_brand", "category", "category_confidence", "description", "products", "markets"],
}

PROMPT = """You fill a brand's profile for a creator advertising program. A brand pasted its website; below is what we
read from it. Use ONLY this evidence. Never invent products, handles or markets.

Return:
- name: the brand's name as customers know it (not a page title or slogan).
- is_consumer_brand: false for B2B software, agencies, services, marketplaces or empty/parked sites.
- category: the ONE category of what the brand mainly sells (Other for non-consumer brands).
  Beauty = makeup, nails, fragrance, body care. Skincare = serums, moisturisers, SPF. Haircare = hair products/tools.
  Fashion = clothing, shoes, bags, jewellery, accessories. Wellness = supplements, sleep, health, self-care.
  Fitness = sportswear and training gear. Food & drink = food, snacks, drinks, coffee. Home = homeware, kitchen,
  candles, cleaning. Baby & kids. Pets. Tech = electronics, gadgets, apps for consumers.
- category_confidence: high when the products clearly show it, medium when likely, low when the evidence is thin.
- description: ONE sentence, max 22 words, plain words: what they sell and for whom. Example:
  "Glossy Pops makes juicy, non-sticky lip glosses for everyday shine." No hype, no slogans, no prices.
- instagram / tiktok: the brand's own handle without @, only when a link or @handle for it appears in the evidence.
- products: up to 3 real product names that appear in the evidence, best-known first. [] if none.
- markets: where it sells, only from clear evidence (currency, shipping notes, country pages). [] if unclear."""


def _visible_text(html: str) -> str:
    html = re.sub(r"(?is)<(script|style|noscript|svg|template)[^>]*>.*?</\1>", " ", html or "")
    text = unescape(re.sub(r"(?s)<[^>]+>", " ", html))
    return re.sub(r"\s+", " ", text).strip()


def _meta(html: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    t = re.search(r"(?is)<title[^>]*>(.*?)</title>", html or "")
    if t:
        out["title"] = unescape(t.group(1)).strip()[:200]
    for key in ("description", "og:title", "og:description", "og:site_name"):
        m = re.search(r'(?is)<meta[^>]+(?:name|property)=["\']%s["\'][^>]+content=["\']([^"\']{2,400})' % re.escape(key),
                      html or "")
        if m:
            out[key] = unescape(m.group(1)).strip()
    return out


def _socials(html: str) -> Dict[str, str]:
    out = {}
    ig = re.findall(r"instagram\.com/([A-Za-z0-9._]{2,30})", html or "")
    tt = re.findall(r"tiktok\.com/@([A-Za-z0-9._]{2,30})", html or "")
    ig = [h for h in ig if h.lower() not in ("p", "reel", "reels", "explore", "accounts", "stories", "tv")]
    if ig:
        out["instagram"] = ig[0].strip(".")
    if tt:
        out["tiktok"] = tt[0].strip(".")
    return out


def evidence(site: str, html: Optional[str] = None, products: Optional[List[Dict[str, Any]]] = None,
             reader_timeout: float = 8) -> Dict[str, Any]:
    """What we read from the site. ``html`` reuses a homepage fetch the caller already made."""
    if html is None:
        try:
            r = requests.get(f"https://{site}/", headers={"User-Agent": _UA, "Accept": "text/html"}, timeout=8,
                             allow_redirects=True)
            html = r.text if r.status_code == 200 else ""
        except Exception:  # noqa: BLE001
            html = ""
    text = _visible_text(html)
    if len(text) < THIN_TEXT:  # rendered in JavaScript: ask a reader that runs the page
        try:
            jr = requests.get(f"https://r.jina.ai/https://{site}", timeout=reader_timeout, headers={"User-Agent": _UA})
            if jr.status_code == 200 and len(jr.text) > len(text):
                text = jr.text
        except Exception:  # noqa: BLE001
            pass
    return {"website": site, "meta": _meta(html), "socials": _socials(html), "text": text[:TEXT_LIMIT],
            "products": [p.get("title") for p in (products or []) if p.get("title")][:12]}


def has_evidence(ev: Dict[str, Any]) -> bool:
    return bool(len(ev.get("text") or "") > 80 or ev.get("meta") or ev.get("products"))


def _prompt(ev: Dict[str, Any]) -> str:
    parts = [PROMPT, f"Website: {ev['website']}"]
    if ev.get("meta"):
        parts.append("Page tags: " + json.dumps(ev["meta"], ensure_ascii=False))
    if ev.get("socials"):
        parts.append("Social links on the page: " + json.dumps(ev["socials"]))
    if ev.get("products"):
        parts.append("Store products: " + "; ".join(ev["products"]))
    parts.append("Website text:\n<website>\n" + (ev.get("text") or "") + "\n</website>")
    return "\n\n".join(parts)


def scan(ev: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Gemini's structured read of the evidence, or None."""
    key = os.getenv("GEMINI_API_KEY")
    if not key or not has_evidence(ev):
        return None
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL}:generateContent?key={key}"
    payload = {"contents": [{"role": "user", "parts": [{"text": _prompt(ev)}]}],
               "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json",
                                    "responseSchema": SCHEMA}}
    try:
        resp = requests.post(url, json=payload, timeout=25)
        resp.raise_for_status()
        data = resp.json()
    except Exception as err:  # noqa: BLE001  (never put the URL in logs: it carries the key)
        print(f"[brand scan] Gemini call failed for {ev.get('website')}: {type(err).__name__}")
        return None
    try:
        from services.gemini_usage import record_gemini_usage
        record_gemini_usage("brand_program_scan", MODEL, data)
    except Exception:  # noqa: BLE001
        pass
    try:
        text = data["candidates"][0]["content"]["parts"][0]["text"].strip()
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
        out = json.loads(text)
    except (KeyError, IndexError, ValueError, TypeError):
        print(f"[brand scan] unreadable Gemini answer for {ev.get('website')}")
        return None
    return out if isinstance(out, dict) else None
