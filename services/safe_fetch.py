"""Bounded page fetches for scrapers that run inside crons (local spots, brand images, contact emails).

Dec 10 2026: the local-spots enrich cron froze its whole server from 05:40 UTC. A website returned a huge (or
endless) page; the full body was downloaded and then scanned with regexes that hold Python's GIL, so the cron
never reached its time budget and every request sharing that server (Stripe webhook, sessions, brand pages)
timed out with it. These helpers cap both: how much of a page is read, and how much text a regex ever sees.
"""
from __future__ import annotations

import re
import time
from typing import Dict, List, Optional, Tuple

import requests

MAX_BYTES = 1_500_000      # plenty for any homepage's <head>, logo and contact links
MAX_SECONDS = 15.0         # total read time, not per socket read (a trickling server can't hold us)


def fetch_text(url: str, headers: Optional[Dict[str, str]] = None, timeout: float = 10.0,
               max_bytes: int = MAX_BYTES, max_seconds: float = MAX_SECONDS) -> Tuple[Optional[requests.Response], str]:
    """(response, text) with at most max_bytes read within max_seconds. Raises requests errors like requests.get."""
    started = time.monotonic()
    resp = requests.get(url, headers=headers or {}, timeout=timeout, allow_redirects=True, stream=True)
    chunks: List[bytes] = []
    size = 0
    try:
        for chunk in resp.iter_content(64 * 1024):
            if not chunk:
                continue
            chunks.append(chunk)
            size += len(chunk)
            if size >= max_bytes or time.monotonic() - started > max_seconds:
                break
    finally:
        resp.close()
    raw = b"".join(chunks)[:max_bytes]
    enc = resp.encoding or "utf-8"
    try:
        text = raw.decode(enc, errors="replace")
    except LookupError:
        text = raw.decode("utf-8", errors="replace")
    return resp, text


_EMAIL_AT = re.compile(r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63}){0,4}\.[A-Za-z]{2,24}")


def emails_in(text: str, limit: int = 200) -> List[str]:
    """Emails in a page, scanning only short windows around each '@' (linear time, whatever the page holds)."""
    text = (text or "").replace("%40", "@").replace("&#64;", "@")
    out: List[str] = []
    start = 0
    while len(out) < limit:
        at = text.find("@", start)
        if at < 0:
            break
        window = text[max(0, at - 70): at + 140]
        m = _EMAIL_AT.search(window)
        if m:
            out.append(m.group(0))
        start = at + 1
    return out
