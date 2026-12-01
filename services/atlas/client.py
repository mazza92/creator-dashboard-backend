"""Atlas intake client for workers (Hermes VPS, local scrapers). Needs only the API, never DATABASE_URL:
    NEWCOLLAB_API_BASE   e.g. https://api.newcollab.co
    ATLAS_INTAKE_KEY     the worker key (same value as the backend's ATLAS_INTAKE_KEY)
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Set

import requests

CHUNK = 100
TIMEOUT = 60


def _base() -> str:
    base = (os.getenv("NEWCOLLAB_API_BASE") or "").rstrip("/")
    if not base:
        raise RuntimeError("NEWCOLLAB_API_BASE is not set")
    return base


def _headers() -> Dict[str, str]:
    key = os.getenv("ATLAS_INTAKE_KEY") or ""
    if not key:
        raise RuntimeError("ATLAS_INTAKE_KEY is not set")
    return {"X-Atlas-Key": key, "Content-Type": "application/json"}


def known_sites(http: Optional[Callable] = None) -> Set[str]:
    resp = (http or requests.get)(f"{_base()}/api/atlas/intake/known-sites", headers=_headers(), timeout=TIMEOUT)
    resp.raise_for_status()
    return set(resp.json().get("sites") or [])


def idempotency_key(source: str, brand: Dict[str, Any], day: Optional[str] = None) -> str:
    from services.atlas.identity import core_name, site_key
    ident = site_key(brand.get("website")) or core_name(brand.get("brand_name")) or "unknown"
    return f"{source}:{ident}:{day or datetime.now(timezone.utc).date().isoformat()}"


def post_brands(brands: List[Dict[str, Any]], source: str, http: Optional[Callable] = None) -> Dict[str, int]:
    """Send observations to /api/atlas/intake in chunks. Returns {'created', 'matched', 'replayed', 'rejected'}."""
    totals = {"created": 0, "matched": 0, "replayed": 0, "rejected": 0}
    post = http or requests.post
    for i in range(0, len(brands), CHUNK):
        chunk = [{**b, "idempotency_key": b.get("idempotency_key") or idempotency_key(source, b)}
                 for b in brands[i:i + CHUNK]]
        resp = post(f"{_base()}/api/atlas/intake", json={"source": source, "brands": chunk}, headers=_headers(),
                    timeout=TIMEOUT)
        resp.raise_for_status()
        for r in resp.json().get("results") or []:
            outcome = r.get("outcome") or "rejected"
            totals[outcome] = totals.get(outcome, 0) + 1
            if outcome == "rejected":
                print(f"[Atlas] rejected {r.get('brand_name')}: {r.get('error')}")
    return totals
