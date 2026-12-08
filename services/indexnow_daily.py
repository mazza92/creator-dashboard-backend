"""Daily IndexNow ping for brand pages that are new or changed (Dec 2026).

Bing, Copilot and ChatGPT search pick pages up from IndexNow within hours instead of waiting for a crawl. Each run
submits published /brand/<slug> pages whose content changed since the last successful run (published, enriched,
description rewritten), plus the brand index pages. The key file is served at https://newcollab.co/<key>.txt.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional

from psycopg2.extras import RealDictCursor

SITE = "https://newcollab.co"
KEY = "5b821f1380424d116b8da378e4ca2f143a13f7236d7dd3db58d09cb3e0aeb736"
API = "https://api.indexnow.org/indexnow"
BATCH = 9000            # IndexNow accepts up to 10,000 URLs per request
FIRST_WINDOW = timedelta(days=3)
HUBS = ("/directory", "/pr-list")

DDL = """
CREATE TABLE IF NOT EXISTS indexnow_runs (
    id SERIAL PRIMARY KEY,
    ran_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    since TIMESTAMPTZ,
    urls INTEGER NOT NULL DEFAULT 0,
    ok BOOLEAN NOT NULL DEFAULT FALSE,
    status INTEGER
)
"""

# Same "content date" the brand index uses, so a page counts as changed when what readers see changed.
CHANGED_SQL = """
    SELECT slug FROM pr_brands
    WHERE COALESCE(status, 'published') = 'published' AND slug IS NOT NULL
      AND GREATEST(created_at, published_at, enriched_at, description_rewritten_at) > %s
    ORDER BY GREATEST(created_at, published_at, enriched_at, description_rewritten_at) DESC
"""


def _since(cur, now: datetime) -> datetime:
    cur.execute("SELECT MAX(ran_at) AS at FROM indexnow_runs WHERE ok")
    last = (cur.fetchone() or {}).get("at")
    if not last:
        return now - FIRST_WINDOW
    return last - timedelta(minutes=10)  # small overlap: nothing slips between runs


def changed_urls(conn, since: datetime) -> List[str]:
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute(CHANGED_SQL, (since,))
    return [f"{SITE}/brand/{r['slug']}" for r in cur.fetchall() if r.get("slug")]


def submit(urls: List[str], post: Optional[Callable] = None) -> int:
    """POST one batch to IndexNow; returns the HTTP status (200/202 = accepted)."""
    if post is None:
        import requests
        post = requests.post
    res = post(API, json={"host": "newcollab.co", "key": KEY, "keyLocation": f"{SITE}/{KEY}.txt", "urlList": urls},
               headers={"Content-Type": "application/json; charset=utf-8"}, timeout=20)
    return int(getattr(res, "status_code", 0) or 0)


def run(conn, now: Optional[datetime] = None, post: Optional[Callable] = None) -> Dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute(DDL)
    conn.commit()
    since = _since(cur, now)
    brands = changed_urls(conn, since)
    urls = ([f"{SITE}{p}" for p in HUBS] if brands else []) + brands
    status, ok = None, True
    for i in range(0, len(urls), BATCH):
        status = submit(urls[i:i + BATCH], post=post)
        ok = ok and status in (200, 202)
    cur.execute("INSERT INTO indexnow_runs (ran_at, since, urls, ok, status) VALUES (%s, %s, %s, %s, %s)",
                (now, since, len(urls), ok, status))
    conn.commit()
    return {"since": since.isoformat(), "brand_pages": len(brands), "submitted": len(urls), "ok": ok, "status": status}
