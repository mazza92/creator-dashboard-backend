"""Creator Instagram profile via Apify's Instagram profile scraper (Dec 2026).

Why: Instagram blocks requests from our servers (no residential proxy is configured; IG_PROXY is a placeholder)
and Instagram Login needs Meta's Advanced Access, so the in-house scraper often returns nothing and Instagram
creators get stuck in onboarding. Apify returns followers, bio, avatar and the latest posts with captions, in the
same shape services.inhouse_social_scraper builds (followersCount, latestPosts, ...).

Each call is one Apify run, logged in apify_spend and refused once the shared daily Apify budget
(services.radar_source, APIFY_DAILY_USD) is reached. Callers fall back to the in-house scraper.
"""

from __future__ import annotations

import os
import re
from typing import Any, Dict, List, Optional

import requests

ACTOR = os.getenv("APIFY_INSTAGRAM_ACTOR", "apify~instagram-profile-scraper")
API = "https://api.apify.com/v2"
EST_USD = 0.003  # per profile (pay per result, ~$2.60 / 1,000)
TIMEOUT_S = 40  # one onboarding request: leave time for the in-house fallback


class ApifyInstagramError(RuntimeError):
    pass


def _token() -> str:
    return (os.getenv("APIFY_TOKEN") or "").strip()


def available() -> bool:
    return bool(_token()) and (os.getenv("APIFY_INSTAGRAM_ENABLED", "1").strip().lower() not in ("0", "false", "off"))


def _post(p: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "likesCount": int(p.get("likesCount") or 0),
        "commentsCount": int(p.get("commentsCount") or 0),
        "videoViewCount": int(p.get("videoViewCount") or p.get("videoPlayCount") or 0),
        "caption": p.get("caption") or "",
        "displayUrl": p.get("displayUrl") or "",
        "timestamp": p.get("timestamp") or "",
        "isPinnedItem": bool(p.get("isPinned") or p.get("isPinnedItem")),
        "shortCode": p.get("shortCode") or "",
        "url": p.get("url") or (f"https://www.instagram.com/p/{p['shortCode']}/" if p.get("shortCode") else ""),
        "type": p.get("type") or "",
        "videoUrl": p.get("videoUrl") or "",
        "hashtags": p.get("hashtags") or [],
    }


def to_profile(item: Dict[str, Any], handle: str, limit: int = 12) -> Dict[str, Any]:
    """Apify item -> the shared Instagram profile shape."""
    posts: List[Dict[str, Any]] = [_post(p) for p in (item.get("latestPosts") or [])[:limit] if isinstance(p, dict)]
    return {
        "username": item.get("username") or handle,
        "fullName": item.get("fullName") or "",
        "biography": item.get("biography") or "",
        "externalUrl": item.get("externalUrl") or "",
        "followersCount": int(item.get("followersCount") or 0),
        "followsCount": int(item.get("followsCount") or 0),
        "postsCount": int(item.get("postsCount") or len(posts)),
        "isVerified": bool(item.get("verified")),
        "isPrivate": bool(item.get("private")),
        "isBusinessAccount": bool(item.get("isBusinessAccount")),
        "businessCategoryName": item.get("businessCategoryName") or "",
        "profile_pic_url": item.get("profilePicUrlHD") or item.get("profilePicUrl") or "",
        "latestPosts": posts,
        "_source": "apify",
    }


def fetch_profile(handle: str, limit: int = 12, post=None) -> Dict[str, Any]:
    """One synchronous Apify run for @handle. Raises ApifyInstagramError on any failure."""
    from services import radar_source

    handle = (handle or "").strip().lstrip("@").lower()
    if not re.match(r"^[a-z0-9._]{1,30}$", handle):
        raise ApifyInstagramError("invalid handle")
    if not available():
        raise ApifyInstagramError("Apify not configured")
    ledger = radar_source._ledger()
    try:
        if ledger is not None and radar_source.spent_today(ledger) + EST_USD > radar_source.daily_budget_usd():
            raise ApifyInstagramError("Apify daily budget reached")
        send = post or requests.post
        try:
            resp = send(f"{API}/acts/{ACTOR}/run-sync-get-dataset-items",
                        params={"timeout": TIMEOUT_S - 5},
                        headers={"Authorization": f"Bearer {_token()}"},
                        json={"usernames": [handle], "resultsLimit": limit}, timeout=TIMEOUT_S)
        except requests.RequestException as err:
            raise ApifyInstagramError(f"request failed: {type(err).__name__}") from err
        if ledger is not None:
            ledger.cursor().execute("INSERT INTO apify_spend (caller, items, est_usd, run_id) VALUES (%s, %s, %s, %s)",
                                    ("ig_profile", 1, EST_USD, None))
        if resp.status_code >= 300:
            raise ApifyInstagramError(f"HTTP {resp.status_code}")
        items = resp.json() or []
    finally:
        if ledger is not None:
            ledger.close()
    item = next((i for i in items if isinstance(i, dict)
                 and str(i.get("username") or "").lower() == handle and not i.get("error")), None)
    if not item:
        raise ApifyInstagramError(f"no profile for @{handle}")
    return to_profile(item, handle, limit)
