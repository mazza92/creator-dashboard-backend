"""TikTok data for the Gifting Radar, behind one small interface so the actor can be swapped.

Apify runs start async (a search takes 20-90s and Vercel requests can't wait); a later poll
reads the run and its dataset. The token only ever comes from APIFY_TOKEN, server-side.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import requests

ACTOR = os.getenv("RADAR_APIFY_ACTOR", "clockworks~tiktok-scraper")
_API = "https://api.apify.com/v2"
# Pay-per-event pricing seen on the actor (Oct 2026): $0.005 per start + $0.003 per result.
EST_START_USD = 0.005
EST_RESULT_USD = 0.0037


class SourceUnavailable(RuntimeError):
    pass


def _headers() -> Dict[str, str]:
    token = (os.getenv("APIFY_TOKEN") or "").strip()
    if not token:
        raise SourceUnavailable("APIFY_TOKEN not configured")
    return {"Authorization": f"Bearer {token}"}


# Dec 15 2026: one daily ceiling for every Apify run, whatever starts it (sweep, brand scans, video downloads,
# cover refreshes, UGC program). Each start is logged in apify_spend with its estimated cost; once today's total
# would pass APIFY_DAILY_USD the start is refused with SourceUnavailable, which every caller already handles.
DAILY_USD_DEFAULT = 3.0
MEDIA_EXTRA_USD = 0.002  # video + cover download on top of the per-result price (estimate)
_LEDGER_DDL = """CREATE TABLE IF NOT EXISTS apify_spend (
    id BIGSERIAL PRIMARY KEY, at TIMESTAMPTZ NOT NULL DEFAULT NOW(), caller TEXT NOT NULL,
    items INT NOT NULL DEFAULT 0, est_usd NUMERIC(10,4) NOT NULL DEFAULT 0, run_id TEXT)"""


def daily_budget_usd() -> float:
    try:
        return float(os.getenv("APIFY_DAILY_USD") or DAILY_USD_DEFAULT)
    except ValueError:
        return DAILY_USD_DEFAULT


def _ledger():
    """A short-lived autocommit connection for the spend ledger, or None (no DATABASE_URL, DB down)."""
    url = os.getenv("DATABASE_URL")
    if not url:
        return None
    try:
        import psycopg2
        conn = psycopg2.connect(url, connect_timeout=5)
        conn.autocommit = True
        conn.cursor().execute(_LEDGER_DDL)
        return conn
    except Exception as err:
        print(f"[apify] spend ledger unavailable: {type(err).__name__}: {err}")
        return None


def spent_today(conn) -> float:
    cur = conn.cursor()
    cur.execute("""SELECT COALESCE(SUM(est_usd), 0) FROM apify_spend
                   WHERE at >= date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'""")
    return float(cur.fetchone()[0] or 0)


def _start(body: Dict[str, Any], caller: str, items: int, est: float) -> str:
    """Start one actor run inside the daily budget and log it. Returns the Apify run id."""
    ledger = _ledger()
    try:
        if ledger is not None and spent_today(ledger) + est > daily_budget_usd():
            raise SourceUnavailable(f"apify daily budget reached (${daily_budget_usd():.2f})")
        resp = requests.post(f"{_API}/acts/{ACTOR}/runs", headers=_headers(), json=body, timeout=30)
        if resp.status_code >= 300:
            raise SourceUnavailable(f"apify start failed: HTTP {resp.status_code}")
        run_id = str(resp.json()["data"]["id"])
        if ledger is not None:
            ledger.cursor().execute("INSERT INTO apify_spend (caller, items, est_usd, run_id) VALUES (%s, %s, %s, %s)",
                                    (caller, int(items), round(est, 4), run_id))
        return run_id
    finally:
        if ledger is not None:
            ledger.close()


def estimate_cost(videos: int) -> float:
    return round(EST_START_USD + EST_RESULT_USD * max(0, videos), 4)


def run_input(hashtags: List[str], queries: List[str], per_query: int) -> Dict[str, Any]:
    return {
        "hashtags": list(hashtags),
        "searchQueries": list(queries),
        "searchSection": "/video",
        "resultsPerPage": int(per_query),
        "shouldDownloadVideos": False,
        "shouldDownloadCovers": False,
        "shouldDownloadAvatars": False,
        "shouldDownloadSlideshowImages": False,
        "shouldDownloadMusicCovers": False,
        "commentsPerPost": 0,
        "scrapeRelatedVideos": False,
    }


def start_run(hashtags: List[str], queries: List[str], per_query: int) -> str:
    """Kick off one actor run for every stale hashtag + query. Returns the Apify run id."""
    items = (len(hashtags) + len(queries)) * int(per_query)
    return _start(run_input(hashtags, queries, per_query), "search", items, estimate_cost(items))


def start_posts_run(post_urls: List[str]) -> str:
    """Re-fetch specific videos (fresh cover links). Returns the Apify run id."""
    body = {**run_input([], [], 1), "postURLs": list(post_urls)}
    body.pop("searchQueries", None)
    body.pop("hashtags", None)
    return _start(body, "posts", len(post_urls), estimate_cost(len(post_urls)))


def start_media_run(post_urls: List[str]) -> str:
    """Re-fetch specific videos and download the video file and cover into the run's key-value store, so
    services.tiktok_media can copy them into our own storage. Returns the Apify run id."""
    body = {**run_input([], [], 1), "postURLs": list(post_urls), "shouldDownloadVideos": True,
            "shouldDownloadCovers": True}
    body.pop("searchQueries", None)
    body.pop("hashtags", None)
    n = len(post_urls)
    return _start(body, "media", n, estimate_cost(n) + MEDIA_EXTRA_USD * n)


def download(url: str, timeout: int = 60) -> Optional[bytes]:
    """Bytes of a file the actor stored (Apify key-value record) or a public URL; None on failure."""
    headers = _headers() if url.startswith(_API) else {}
    try:
        resp = requests.get(url, headers=headers, timeout=timeout)
    except Exception as err:
        print(f"[radar] download failed {url[:80]}: {err}")
        return None
    return resp.content if resp.status_code == 200 and resp.content else None


def run_state(run_id: str) -> Dict[str, Any]:
    """{status, cost_usd, dataset_id, finished}."""
    resp = requests.get(f"{_API}/actor-runs/{run_id}", headers=_headers(), timeout=20)
    if resp.status_code >= 300:
        raise SourceUnavailable(f"apify run lookup failed: HTTP {resp.status_code}")
    data = resp.json().get("data") or {}
    status = str(data.get("status") or "")
    return {
        "status": status,
        "finished": status in ("SUCCEEDED", "FAILED", "ABORTED", "TIMED-OUT"),
        "ok": status == "SUCCEEDED",
        "cost_usd": float(data.get("usageTotalUsd") or 0),
        "dataset_id": data.get("defaultDatasetId"),
        "items_so_far": int(((data.get("chargedEventCounts") or {}).get("result")) or 0),
    }


def abort_run(run_id: str) -> None:
    """Stop a slow run; what it already pushed to its dataset stays readable."""
    try:
        requests.post(f"{_API}/actor-runs/{run_id}/abort", headers=_headers(), timeout=20)
    except Exception as err:  # best effort: the run ends on its own anyway
        print(f"[radar] abort failed run={run_id}: {err}")


def fetch_items(dataset_id: str, limit: int = 400) -> List[Dict[str, Any]]:
    resp = requests.get(f"{_API}/datasets/{dataset_id}/items", headers=_headers(),
                        params={"clean": 1, "limit": int(limit)}, timeout=60)
    if resp.status_code >= 300:
        raise SourceUnavailable(f"apify dataset fetch failed: HTTP {resp.status_code}")
    items = resp.json()
    return items if isinstance(items, list) else []


def _when(item: Dict[str, Any]) -> Optional[datetime]:
    raw = item.get("createTimeISO")
    if raw:
        try:
            return datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except ValueError:
            pass
    try:
        return datetime.fromtimestamp(int(item.get("createTime")), tz=timezone.utc)
    except (TypeError, ValueError, OSError):
        return None


def normalize(item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Actor output -> the radar's video object. None for rows without an id or author."""
    vid = str(item.get("id") or "").strip()
    author = item.get("authorMeta") or {}
    handle = str(author.get("name") or "").strip().lstrip("@").lower()
    if not vid or not handle:
        return None
    mentions = [str(m.get("name") or "").strip().lstrip("@").lower()
                for m in item.get("detailedMentions") or [] if isinstance(m, dict)]
    return {
        "tiktok_id": vid,
        "url": item.get("webVideoUrl") or f"https://www.tiktok.com/@{handle}/video/{vid}",
        "caption": str(item.get("text") or "")[:2000],
        "hashtags": [str(h.get("name") or "").lower() for h in item.get("hashtags") or []
                     if isinstance(h, dict) and h.get("name")],
        "mentions": [m for m in mentions if m],
        "mention_names": [str(m).strip().lstrip("@") for m in item.get("mentions") or [] if m],
        "views": int(item.get("playCount") or 0),
        "likes": int(item.get("diggCount") or 0),
        "created_at": _when(item),
        "cover_url": (item.get("videoMeta") or {}).get("coverUrl") or None,
        "is_ad": bool(item.get("isAd")),
        "is_sponsored": bool(item.get("isSponsored")),
        "language": str(item.get("textLanguage") or "").lower() or None,
        "query": item.get("searchQuery") or None,
        "creator": {
            "handle": handle,
            "followers": int(author.get("fans") or 0),
            "region": author.get("region") or None,
            "bio": str(author.get("signature") or "")[:500],
        },
    }
