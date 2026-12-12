"""Creator intro video: a 30-second intro recorded as 3 takes of up to 10 s, from a script we write for them.

Why (Dec 2026): brands decide in seconds whether a creator can talk to camera. A short intro at the top of the
kit (/kit/<slug>) answers that before they scroll; admins see it when approving; pitches mention it.

"Your 30-second creator introduction": three sections, each its own recording of up to 10 s. Creators get a
prompt and an example line (personalised with name / niches / city), never a script to read:
  1 "Meet me"                name, location, what they create (front camera)
  2 "Product example"      any product near them, shown as they would to their audience (back camera ok)
  3 "Let's create together"  they'd love to work with brands (front camera)

Moderation: a saved intro is ``pending_review`` until an admin approves it (approving a pending creator approves
their pending intro too) or rejects it with a note (Polly tells the creator). Only an approved intro reaches the
public kit and the pitch kit line. Captions: a cron transcribes each take with Gemini after the save.

Storage: Supabase Storage bucket ``creator-intros`` (public read), created lazily here with the service key.
Files go browser -> Supabase directly with a signed upload URL (a Vercel function caps bodies at 4.5 MB):
  {creator_id}/{batch}/take{n}.{mp4|webm}, .../take{n}.jpg (poster), .../thumb.jpg (3-panel composite).
Saving only accepts public URLs of that bucket under the creator's own folder.

Table creator_intros: one row per creator (takes JSONB, thumb_url, script JSONB as it was when saved).
"""

from __future__ import annotations

import json
import os
import re
import secrets
from typing import Any, Dict, Iterable, List, Optional, Tuple

import requests
from psycopg2.extras import RealDictCursor

BUCKET = "creator-intros"
TAKE_COUNT = 3
MAX_FILE_BYTES = 25 * 1024 * 1024
# Live browser recordings only (MediaRecorder): no camera-roll uploads, so no video/quicktime.
VIDEO_MIMES = {"video/mp4": "mp4", "video/webm": "webm"}
IMAGE_MIMES = {"image/jpeg": "jpg"}
ALLOWED_MIMES = list(VIDEO_MIMES) + list(IMAGE_MIMES)
SLOTS = ("take1", "take2", "take3", "poster1", "poster2", "poster3", "thumb")
MAX_DURATION_MS = 11_000  # 10 s takes, 1 s of slack for recorder start/stop

_BATCH_RE = re.compile(r"^[0-9a-f]{8,32}$")
_FILE_RE = re.compile(r"^(take[1-3]\.(?:mp4|webm)|take[1-3]\.jpg|thumb\.jpg)$")
_READY = False
_BUCKET_READY = False


# ---------------------------------------------------------------- storage

def _storage() -> Tuple[str, str]:
    """(SUPABASE_URL, service key). SUPABASE_KEY is the secret key the other Storage writers use."""
    base = (os.getenv("SUPABASE_URL") or "").rstrip("/")
    key = os.getenv("SUPABASE_KEY") or os.getenv("SUPABASE_SERVICE_ROLE_KEY") or ""
    return base, key


def _headers(key: str, json_body: bool = True) -> Dict[str, str]:
    from services.supabase_headers import supabase_auth_headers
    headers = dict(supabase_auth_headers(key))
    if json_body:
        headers["Content-Type"] = "application/json"
    return headers


def public_prefix() -> str:
    base, _ = _storage()
    return f"{base}/storage/v1/object/public/{BUCKET}/"


def public_url(path: str) -> str:
    return f"{public_prefix()}{path}"


def ensure_bucket() -> bool:
    """Create the public bucket once per process. 'Already exists' counts as success."""
    global _BUCKET_READY
    if _BUCKET_READY:
        return True
    base, key = _storage()
    if not base or not key:
        return False
    try:
        resp = requests.post(
            f"{base}/storage/v1/bucket", headers=_headers(key), timeout=10,
            json={"id": BUCKET, "name": BUCKET, "public": True, "file_size_limit": MAX_FILE_BYTES,
                  "allowed_mime_types": ALLOWED_MIMES})
    except Exception as err:
        print(f"[creator_intro] bucket ensure failed: {err}")
        return False
    text = (resp.text or "").lower()
    if resp.status_code in (200, 201) or resp.status_code == 409 or "already exists" in text or "duplicate" in text:
        _BUCKET_READY = True
        return True
    print(f"[creator_intro] bucket ensure -> {resp.status_code}: {resp.text[:160]}")
    return False


def new_batch() -> str:
    return secrets.token_hex(8)


def object_path(creator_id: int, batch: str, slot: str, mime: str) -> str:
    """'take2' + video/webm -> '{cid}/{batch}/take2.webm'; 'poster2' -> '.../take2.jpg'; 'thumb' -> '.../thumb.jpg'."""
    if slot not in SLOTS:
        raise ValueError("slot must be take1-3, poster1-3 or thumb")
    if not _BATCH_RE.match(batch or ""):
        raise ValueError("bad batch")
    if slot.startswith("take"):
        if mime not in VIDEO_MIMES:
            raise ValueError("takes must be video/mp4 or video/webm")
        name = f"{slot}.{VIDEO_MIMES[mime]}"
    else:
        if mime not in IMAGE_MIMES:
            raise ValueError("posters and the thumbnail must be image/jpeg")
        name = f"take{slot[-1]}.jpg" if slot.startswith("poster") else "thumb.jpg"
    return f"{int(creator_id)}/{batch}/{name}"


def signed_upload(creator_id: int, slot: str, mime: str, batch: Optional[str] = None) -> Dict[str, str]:
    """A one-shot signed upload URL the browser PUTs the file to. Raises ValueError (bad input) or RuntimeError."""
    batch = (batch or "").strip().lower() or new_batch()
    path = object_path(creator_id, batch, slot, mime)
    base, key = _storage()
    if not base or not key:
        raise RuntimeError("storage is not configured")
    ensure_bucket()
    resp = requests.post(f"{base}/storage/v1/object/upload/sign/{BUCKET}/{path}",
                         headers={**_headers(key), "x-upsert": "true"}, json={}, timeout=15)
    if resp.status_code not in (200, 201):
        raise RuntimeError(f"sign failed ({resp.status_code}): {resp.text[:160]}")
    data = resp.json() if resp.content else {}
    rel = str(data.get("url") or data.get("signedURL") or data.get("signedUrl") or "")
    token = data.get("token")
    if not rel:
        raise RuntimeError("sign returned no url")
    if rel.startswith("http"):
        upload_url = rel
    elif rel.startswith("/storage/v1"):
        upload_url = f"{base}{rel}"
    else:
        upload_url = f"{base}/storage/v1{rel if rel.startswith('/') else '/' + rel}"
    if token and "token=" not in upload_url:
        upload_url += ("&" if "?" in upload_url else "?") + f"token={token}"
    return {"upload_url": upload_url, "public_url": public_url(path), "batch": batch}


def path_from_url(url: Any, creator_id: int) -> Optional[str]:
    """The object path when ``url`` is a public URL of our bucket inside this creator's folder, else None."""
    if not isinstance(url, str) or not url:
        return None
    prefix = public_prefix()
    if not prefix.startswith("http") or not url.startswith(prefix):
        return None
    path = url[len(prefix):]
    parts = path.split("/")
    if len(parts) != 3 or parts[0] != str(int(creator_id)):
        return None
    if not _BATCH_RE.match(parts[1]) or not _FILE_RE.match(parts[2]):
        return None
    return path


def delete_objects(paths: Iterable[str]) -> bool:
    """Best effort: remove objects from the bucket. Never raises."""
    paths = sorted({p for p in paths if p})
    if not paths:
        return True
    base, key = _storage()
    if not base or not key:
        return False
    try:
        resp = requests.delete(f"{base}/storage/v1/object/{BUCKET}", headers=_headers(key),
                               json={"prefixes": paths}, timeout=15)
        if resp.status_code not in (200, 204):
            print(f"[creator_intro] delete -> {resp.status_code}: {resp.text[:160]}")
            return False
        return True
    except Exception as err:
        print(f"[creator_intro] delete failed: {err}")
        return False


def _list(prefix: str) -> List[Dict[str, Any]]:
    base, key = _storage()
    if not base or not key:
        return []
    try:
        resp = requests.post(f"{base}/storage/v1/object/list/{BUCKET}", headers=_headers(key), timeout=15,
                             json={"prefix": prefix, "limit": 1000, "offset": 0})
        if resp.status_code != 200:
            return []
        rows = resp.json()
        return rows if isinstance(rows, list) else []
    except Exception as err:
        print(f"[creator_intro] list failed: {err}")
        return []


def folder_paths(creator_id: int, batch: Optional[str] = None) -> List[str]:
    """Every object under {creator_id}/ (or one batch folder). Never raises."""
    cid = str(int(creator_id))
    batches = [batch] if batch else [r.get("name") for r in _list(f"{cid}/") if r.get("name")]
    out = []
    for b in batches:
        if not _BATCH_RE.match(str(b or "")):
            continue
        for row in _list(f"{cid}/{b}/"):
            name = row.get("name")
            if name and (row.get("id") is not None or "." in name):
                out.append(f"{cid}/{b}/{name}")
    return out


def purge_creator_objects(creator_id: int) -> bool:
    """Account deletion: remove every intro file the creator ever uploaded (also abandoned batches)."""
    try:
        return delete_objects(folder_paths(creator_id))
    except Exception as err:
        print(f"[creator_intro] purge objects failed creator={creator_id}: {err}")
        return False


# ---------------------------------------------------------------- table

PENDING_REVIEW, APPROVED, REJECTED = "pending_review", "approved", "rejected"
STATUSES = (PENDING_REVIEW, APPROVED, REJECTED)
CAPTIONS_PENDING, CAPTIONS_DONE, CAPTIONS_FAILED = "pending", "done", "failed"


def ensure_tables(conn) -> None:
    global _READY
    if _READY:
        return
    from services.db_ddl import ensure_columns, ensure_index
    cur = conn.cursor()
    cur.execute("""CREATE TABLE IF NOT EXISTS creator_intros (
        creator_id INT PRIMARY KEY,
        takes JSONB NOT NULL DEFAULT '[]'::jsonb,
        thumb_url TEXT,
        script JSONB,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
    ensure_columns(cur, "ALTER TABLE creator_intros ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT "
                        "'pending_review', ADD COLUMN IF NOT EXISTS review_note TEXT, "
                        "ADD COLUMN IF NOT EXISTS reviewed_at TIMESTAMPTZ, ADD COLUMN IF NOT EXISTS reviewed_by INT, "
                        "ADD COLUMN IF NOT EXISTS captions_status TEXT NOT NULL DEFAULT 'pending'")
    ensure_index(cur, "CREATE INDEX IF NOT EXISTS ix_creator_intros_status ON creator_intros (status, updated_at)")
    ensure_index(cur, "CREATE INDEX IF NOT EXISTS ix_creator_intros_captions "
                      "ON creator_intros (captions_status, updated_at)")
    conn.commit()
    _READY = True


def _table_ready(cur) -> bool:
    cur.execute("SELECT to_regclass('creator_intros') IS NOT NULL AS ok")
    row = cur.fetchone()
    return bool(row and (row["ok"] if isinstance(row, dict) else row[0]))


def _jsonish(value, default):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return default
    return value if value is not None else default


def _iso(value):
    return value.isoformat() if hasattr(value, "isoformat") else value


def serialize(row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """DB row -> Intro: {takes: [{n, video_url, poster_url, mime, duration_ms, caption, transcript}], thumb_url,
    status, review_note, captions_status, reviewed_at, updated_at}."""
    if not row:
        return None
    takes = []
    for t in _jsonish(row.get("takes"), []) or []:
        if not isinstance(t, dict) or not t.get("video_url"):
            continue
        takes.append({"n": t.get("n"), "video_url": t.get("video_url"), "poster_url": t.get("poster_url"),
                      "mime": t.get("mime"), "duration_ms": t.get("duration_ms"), "caption": t.get("caption") or "",
                      "transcript": t.get("transcript") or None})
    if len(takes) < TAKE_COUNT:
        return None
    takes.sort(key=lambda t: int(t.get("n") or 0))
    status = row.get("status") if row.get("status") in STATUSES else PENDING_REVIEW
    return {"takes": takes, "thumb_url": row.get("thumb_url"), "status": status,
            "review_note": row.get("review_note") if status == REJECTED else None,
            "captions_status": row.get("captions_status") or CAPTIONS_PENDING,
            "reviewed_at": _iso(row.get("reviewed_at")), "updated_at": _iso(row.get("updated_at"))}


def _rows(cur, where: str, params) -> List[Dict[str, Any]]:
    """Rows as dicts via to_jsonb, so a column added later reads as unset on an older table."""
    cur.execute(f"SELECT to_jsonb(i) AS j FROM creator_intros i WHERE {where}", params)
    out = []
    for row in cur.fetchall():
        j = row["j"] if isinstance(row, dict) else row[0]
        j = _jsonish(j, {})
        if isinstance(j, dict):
            out.append(j)
    return out


def load_intro(cur, creator_id: int, approved_only: bool = False) -> Optional[Dict[str, Any]]:
    """Read-only (no DDL): the creator's saved Intro (any status, or only an approved one) or None.
    Safe on a database without the table."""
    if not creator_id or not _table_ready(cur):
        return None
    rows = _rows(cur, "creator_id = %s", (creator_id,))
    intro = serialize(rows[0]) if rows else None
    if intro and approved_only and intro["status"] != APPROVED:
        return None
    return intro


def load_intros(cur, creator_ids: Iterable[int]) -> Dict[int, Dict[str, Any]]:
    """{creator_id: Intro} for a list of creators (admin queue), any status."""
    ids = sorted({int(i) for i in creator_ids if i})
    if not ids or not _table_ready(cur):
        return {}
    out = {}
    for row in _rows(cur, "creator_id = ANY(%s)", (ids,)):
        intro = serialize(row)
        if intro:
            out[int(row["creator_id"])] = intro
    return out


def has_intro(conn, creator_id: int, approved_only: bool = False) -> bool:
    """Never raises: used right before a pitch leaves (approved_only=True there)."""
    try:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        return load_intro(cur, creator_id, approved_only=approved_only) is not None
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        return False


def has_approved_intro(conn, creator_id: int) -> bool:
    return has_intro(conn, creator_id, approved_only=True)


# ---------------------------------------------------------------- script

# Creators don't read a script or prepare anything: one prompt per section, plus an example line personalised
# with what we know (name, niches, city), generic otherwise. ``caption`` is the section title (on-video label).
SECTIONS = (
    {"n": 1, "title": "Meet me", "camera": "user",
     "prompt": "Tell brands your name, location and what you create.",
     "tip": "Selfie, phone at eye level, good light."},
    {"n": 2, "title": "Product example", "camera": "environment_ok",
     "prompt": "Grab any product near you and show it the way you would to your audience.",
     "say": "Here's how I'd introduce a product to my audience.",
     "tip": "Skincare, coffee, makeup, a snack: anything works. Keep it natural, not an ad."},
    {"n": 3, "title": "Let's create together", "camera": "user",
     "prompt": "Tell brands you'd love to work with them.",
     "say": "I love creating authentic, engaging content for brands. I'd love to hear what we could create together!",
     "tip": "Back to selfie. Smile, you're done after this one."},
)


def _first_name(profile: Dict[str, Any]) -> str:
    raw = str(profile.get("first_name") or "").strip()
    if not raw:
        theme = profile.get("kit_theme") if isinstance(profile.get("kit_theme"), dict) else {}
        raw = str(theme.get("display_name") or "").strip()
    first = raw.split()[0] if raw else ""
    first = re.sub(r"[^\w'\-]", "", first, flags=re.UNICODE)
    return first[:1].upper() + first[1:] if first else ""


def _niches(profile: Dict[str, Any]) -> List[str]:
    out: List[str] = []
    raw = profile.get("creator_niches")
    if isinstance(raw, (list, tuple)):
        out.extend(str(n) for n in raw if n)
    try:
        from services.public_kit import parse_kit_niches
        out.extend(parse_kit_niches(profile.get("niche")))
    except Exception:
        if profile.get("niche"):
            out.append(str(profile["niche"]))
    seen, clean = set(), []
    for n in out:
        n = n.strip()
        if n and n.lower() not in seen:
            seen.add(n.lower())
            clean.append(n)
    return clean


def _niche_word(niche: str) -> str:
    """'Beauty & Skincare' -> 'beauty': the first part of the niche, lowercased."""
    first = re.split(r"\s*(?:&|/|,| and )\s*", (niche or "").lower())[0].strip()
    return first if 0 < len(first) <= 20 else ""


def _niche_phrase(niches: List[str]) -> str:
    """Up to two niche words: 'beauty and lifestyle'."""
    words: List[str] = []
    for n in niches:
        w = _niche_word(n)
        if w and w not in words:
            words.append(w)
        if len(words) == 2:
            break
    return " and ".join(words)


def _place(profile: Dict[str, Any]) -> str:
    theme = profile.get("kit_theme") if isinstance(profile.get("kit_theme"), dict) else {}
    city = str(profile.get("city") or "").strip()
    if city and ("," in city or any(ch.isdigit() for ch in city)):
        city = city.split(",")[-1].strip() if not any(ch.isdigit() for ch in city.split(",")[-1]) else ""
    if city and not any(ch.isdigit() for ch in city) and len(city) <= 30:
        return city.title() if city.islower() else city
    location = str(theme.get("location") or "").strip()
    if location and len(location) <= 30:
        return location
    code = str(profile.get("country") or "").strip().upper()
    if len(code) == 2:
        try:
            from services.creator_country import _NAMES
            name = _NAMES.get(code)
            if name:
                return ("the " + name) if code in ("US", "GB", "NL") else name
        except Exception:
            pass
    u_country = str(profile.get("u_country") or "").strip()
    if u_country and len(u_country) <= 30:
        return ("the " + u_country) if u_country in ("United States", "United Kingdom", "Netherlands") else u_country
    return ""


def meet_me_line(profile: Dict[str, Any]) -> str:
    """'Hey, I'm Emilie! I'm a beauty and lifestyle creator based in Paris. I love sharing products and
    experiences with my community.' Each part drops out when unknown."""
    name = _first_name(profile)
    niche = _niche_phrase(_niches(profile))
    place = _place(profile)
    who = f"{niche} creator" if niche else "content creator"
    article = "an" if who[0] in "aeiou" else "a"
    line = f"Hey, I'm {name}! " if name else "Hey! "
    line += f"I'm {article} {who}" + (f" based in {place}." if place else ".")
    return line + " I love sharing products and experiences with my community."


def build_script(profile: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """The 3 sections: {n, title, prompt, say (example line), tip, caption (= title), camera}."""
    profile = dict(profile or {})
    if isinstance(profile.get("kit_theme"), str):
        profile["kit_theme"] = _jsonish(profile["kit_theme"], {})
    takes = []
    for sec in SECTIONS:
        say = meet_me_line(profile) if sec["n"] == 1 else sec["say"]
        takes.append({"n": sec["n"], "title": sec["title"], "prompt": sec["prompt"], "say": say,
                      "tip": sec["tip"], "caption": sec["title"], "camera": sec["camera"]})
    return {"takes": takes}


def creator_profile(conn, creator_id: int) -> Dict[str, Any]:
    """What the script uses. to_jsonb(c) so a missing optional column reads as unset."""
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("""SELECT u.first_name, u.country AS u_country, to_jsonb(c) AS c
                   FROM creators c LEFT JOIN users u ON u.id = c.user_id WHERE c.id = %s""", (creator_id,))
    row = cur.fetchone() or {}
    c = _jsonish(row.get("c"), {}) or {}
    return {
        "first_name": row.get("first_name"), "u_country": row.get("u_country"),
        "niche": c.get("niche"), "creator_niches": c.get("creator_niches"), "city": c.get("city"),
        "country": c.get("country"), "kit_theme": _jsonish(c.get("kit_theme"), {}) or {},
        "rates_reel": c.get("rates_reel"), "rates_tiktok": c.get("rates_tiktok"), "rates_photo": c.get("rates_photo"),
    }


def script_for(conn, creator_id: int) -> Dict[str, Any]:
    try:
        return build_script(creator_profile(conn, creator_id))
    except Exception as err:
        print(f"[creator_intro] profile load failed creator={creator_id}: {err}")
        try:
            conn.rollback()
        except Exception:
            pass
        return build_script({})


# ---------------------------------------------------------------- save / delete

def _row_paths(takes: Any, thumb_url: Any, creator_id: int) -> List[str]:
    urls = [thumb_url]
    for t in _jsonish(takes, []) or []:
        if isinstance(t, dict):
            urls += [t.get("video_url"), t.get("poster_url")]
    return [p for p in (path_from_url(u, creator_id) for u in urls) if p]


def validate_takes(creator_id: int, takes: Any, thumb_url: Any) -> List[Dict[str, Any]]:
    """Clean takes sorted by n. Raises ValueError with a message the creator can act on."""
    if not isinstance(takes, list) or len(takes) != TAKE_COUNT:
        raise ValueError("Record all 3 takes before saving.")
    clean: Dict[int, Dict[str, Any]] = {}
    for t in takes:
        if not isinstance(t, dict):
            raise ValueError("Each take must be an object.")
        try:
            n = int(t.get("n"))
        except (TypeError, ValueError):
            raise ValueError("Each take needs n = 1, 2 or 3.")
        if n not in (1, 2, 3) or n in clean:
            raise ValueError("Takes must be n = 1, 2 and 3, once each.")
        video = path_from_url(t.get("video_url"), creator_id)
        if not video or not video.split("/")[-1].startswith(f"take{n}.") or video.endswith(".jpg"):
            raise ValueError(f"Take {n}: video_url must be an uploaded intro video.")
        poster = t.get("poster_url") or None
        if poster is not None:
            ppath = path_from_url(poster, creator_id)
            if not ppath or not ppath.endswith(f"take{n}.jpg"):
                raise ValueError(f"Take {n}: poster_url must be an uploaded intro poster.")
        mime = str(t.get("mime") or "").strip().lower() or None
        if mime is not None and mime not in VIDEO_MIMES:
            raise ValueError(f"Take {n}: unsupported video type.")
        try:
            duration = int(float(t.get("duration_ms")))
        except (TypeError, ValueError):
            raise ValueError(f"Take {n}: duration_ms is required.")
        if duration <= 0:
            raise ValueError(f"Take {n}: duration_ms is required.")
        if duration > MAX_DURATION_MS:
            raise ValueError(f"Take {n} is longer than 10 seconds. Record it again.")
        clean[n] = {"n": n, "video_url": t["video_url"], "poster_url": poster, "mime": mime, "duration_ms": duration}
    if thumb_url and not (path_from_url(thumb_url, creator_id) or "").endswith("/thumb.jpg"):
        raise ValueError("thumb_url must be an uploaded intro thumbnail.")
    return [clean[n] for n in (1, 2, 3)]


def get_intro(conn, creator_id: int) -> Optional[Dict[str, Any]]:
    ensure_tables(conn)
    return load_intro(conn.cursor(cursor_factory=RealDictCursor), creator_id)


def save_intro(conn, creator_id: int, takes: Any, thumb_url: Any = None) -> Dict[str, Any]:
    """Validate, store (replacing any previous intro) as pending_review, then remove the previous files
    best-effort. Returns the Intro plus submitted_for_review (this save submitted a new creator for review)."""
    clean = validate_takes(creator_id, takes, thumb_url)
    ensure_tables(conn)
    script = script_for(conn, creator_id)
    captions = {t["n"]: t.get("caption") or "" for t in script["takes"]}
    for t in clean:
        t["caption"] = captions.get(t["n"], "")
    ensure_tables(conn)
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("SELECT takes, thumb_url FROM creator_intros WHERE creator_id = %s FOR UPDATE", (creator_id,))
    previous = cur.fetchone()
    # Every save (first or re-record) goes back to review, with fresh captions.
    cur.execute("""INSERT INTO creator_intros (creator_id, takes, thumb_url, script, status, captions_status,
                                              created_at, updated_at)
                   VALUES (%s, %s::jsonb, %s, %s::jsonb, 'pending_review', 'pending', NOW(), NOW())
                   ON CONFLICT (creator_id) DO UPDATE SET takes = EXCLUDED.takes, thumb_url = EXCLUDED.thumb_url,
                       script = EXCLUDED.script, status = 'pending_review', review_note = NULL,
                       reviewed_at = NULL, reviewed_by = NULL, captions_status = 'pending', updated_at = NOW()""",
                (creator_id, json.dumps(clean), thumb_url or None, json.dumps(script)))
    # Onboarding: a creator who already picked their niches (step 3) but had no intro was held back from
    # review; the intro is the last thing missing, so it submits them now (same fields step 3 sets).
    cur.execute("""UPDATE creators
                   SET approval_status = 'pending', waitlist_joined_at = COALESCE(waitlist_joined_at, NOW())
                   WHERE id = %s
                     AND (approval_status IS NULL OR BTRIM(approval_status) = ''
                          OR (approval_status = 'pending' AND waitlist_joined_at IS NULL))
                     AND creator_niches IS NOT NULL AND COALESCE(array_length(creator_niches, 1), 0) > 0
                   RETURNING id""", (creator_id,))
    submitted = bool(cur.fetchone())
    conn.commit()
    if previous:
        old = set(_row_paths(previous.get("takes"), previous.get("thumb_url"), creator_id))
        new = set(_row_paths(clean, thumb_url, creator_id))
        delete_objects(old - new)
    out = load_intro(conn.cursor(cursor_factory=RealDictCursor), creator_id) or {}
    out["submitted_for_review"] = submitted
    return out


def delete_intro(conn, creator_id: int) -> bool:
    """Delete the row, then its files (and any other batch folder of this creator) best-effort."""
    ensure_tables(conn)
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("DELETE FROM creator_intros WHERE creator_id = %s RETURNING takes, thumb_url", (creator_id,))
    row = cur.fetchone()
    conn.commit()
    paths = set(_row_paths(row.get("takes"), row.get("thumb_url"), creator_id)) if row else set()
    try:
        paths |= set(folder_paths(creator_id))
    except Exception:
        pass
    delete_objects(paths)
    return bool(row)


# Dec 12: the intro left signup (too many dropped signups). It's an optional portfolio step for approved
# creators now. Flip this back to True to require it at signup again (gate + review-queue filter).
INTRO_REQUIRED_AT_SIGNUP = False
# Creators who signed up after the intro launch must record it before they reach review (when required).
INTRO_REQUIRED_SINCE = "2026-12-11 16:00:00+00"
_DONE_STATUSES = ("approved", "pro_approved", "rejected")


def intro_eligible(approval_status) -> bool:
    """Who is offered the intro (portfolio wizard / card): approved creators only."""
    return str(approval_status or "").strip().lower() in ("approved", "pro_approved")


def intro_missing_sql(alias: str = "c") -> str:
    """SQL condition: this creator must still record their intro (new signup, no intro, not decided yet).
    Only valid when the creator_intros table exists (check _table_ready first)."""
    return f"""(
        {alias}.created_at >= TIMESTAMPTZ '{INTRO_REQUIRED_SINCE}'
        AND COALESCE({alias}.approval_status, '') NOT IN {_DONE_STATUSES!r}
        AND NOT EXISTS (SELECT 1 FROM creator_intros ci_req WHERE ci_req.creator_id = {alias}.id)
    )"""


def intro_required_for(conn, user_id: int) -> bool:
    """Onboarding gate: a creator who signed up after the intro launch and is not approved / rejected must
    have an intro. Signup already marks creators 'pending', so approval_status alone can't tell.
    Never raises: an error reads as 'not required'."""
    if not INTRO_REQUIRED_AT_SIGNUP:
        return False
    try:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("""SELECT id, approval_status, created_at >= TIMESTAMPTZ %s AS is_new
                       FROM creators WHERE user_id = %s""", (INTRO_REQUIRED_SINCE, user_id))
        row = cur.fetchone()
        if not row or not row.get("is_new"):
            return False
        if str(row.get("approval_status") or "").strip().lower() in _DONE_STATUSES:
            return False
        return load_intro(cur, row["id"]) is None
    except Exception as err:
        print(f"[creator_intro] intro gate check failed user={user_id}: {err}")
        try:
            conn.rollback()
        except Exception:
            pass
        return False


# ---------------------------------------------------------------- moderation

DEFAULT_REJECT_NOTE = "Please record it again in good light, with your face and voice clear."
MY_KIT_HREF = "/creator/dashboard/my-kit"


def approve_pending_intro(cur, creator_id: int, admin_id: Optional[int] = None) -> bool:
    """Approving a creator approves their pending intro too. Caller commits. Safe without the table."""
    if not _table_ready(cur):
        return False
    cur.execute("""UPDATE creator_intros SET status = 'approved', review_note = NULL, reviewed_at = NOW(),
                       reviewed_by = %s
                   WHERE creator_id = %s AND status = 'pending_review' RETURNING creator_id""",
                (admin_id, creator_id))
    return bool(cur.fetchone())


def review_intro(conn, creator_id: int, decision: str, note: Optional[str] = None,
                 admin_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """Admin decision on the creator's current intro. None when there is no intro. Raises ValueError.

    A rejection posts one Polly side-chat note: "Your intro needs a new take: <note>"."""
    decision = str(decision or "").strip().lower()
    if decision not in ("approve", "reject"):
        raise ValueError("decision must be approve or reject")
    note = (str(note or "").strip()[:300] or None)
    ensure_tables(conn)
    cur = conn.cursor(cursor_factory=RealDictCursor)
    if decision == "approve":
        cur.execute("""UPDATE creator_intros SET status = 'approved', review_note = NULL, reviewed_at = NOW(),
                           reviewed_by = %s WHERE creator_id = %s RETURNING creator_id""", (admin_id, creator_id))
    else:
        note = note or DEFAULT_REJECT_NOTE
        cur.execute("""UPDATE creator_intros SET status = 'rejected', review_note = %s, reviewed_at = NOW(),
                           reviewed_by = %s WHERE creator_id = %s RETURNING creator_id""",
                    (note, admin_id, creator_id))
    if not cur.fetchone():
        conn.rollback()
        return None
    conn.commit()
    if decision == "reject":
        notify_rejection(conn, creator_id, note)
    return load_intro(cur, creator_id)


def rejection_text(note: str) -> str:
    note = (note or DEFAULT_REJECT_NOTE).strip().rstrip(".")
    return f"Your intro needs a new take: {note}. Record it again from your Portfolio tab, it takes 30 seconds."


def notify_rejection(conn, creator_id: int, note: str) -> bool:
    """One Polly side-chat note per rejection. Never raises."""
    try:
        from services.polly_autopilot import post_thread_note
        chips = [{"id": "intro_retake", "label": "Record a new take", "action": "link", "href": MY_KIT_HREF}]
        ok = post_thread_note(conn, creator_id, rejection_text(note), chips)
        conn.commit()
        return ok
    except Exception as err:
        print(f"[creator_intro] rejection note failed creator={creator_id}: {err}")
        try:
            conn.rollback()
        except Exception:
            pass
        return False


def pending_reviews(conn, limit: int = 50, offset: int = 0, status: str = PENDING_REVIEW) -> Dict[str, Any]:
    """Intros waiting for review (any creator approval status, so re-records after approval are moderated too),
    oldest first, with the creator's basics."""
    if status not in STATUSES:
        raise ValueError("status must be pending_review, approved or rejected")
    ensure_tables(conn)
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("SELECT COUNT(*)::int AS n FROM creator_intros WHERE status = %s", (status,))
    total = cur.fetchone()["n"]
    cur.execute("""SELECT to_jsonb(i) AS j, c.id AS creator_id, c.username, c.kit_slug, c.image_profile,
                          c.approval_status, u.first_name, u.last_name, u.email
                   FROM creator_intros i JOIN creators c ON c.id = i.creator_id
                   LEFT JOIN users u ON u.id = c.user_id
                   WHERE i.status = %s
                   ORDER BY i.updated_at ASC LIMIT %s OFFSET %s""", (status, limit, offset))
    out = []
    for row in cur.fetchall():
        intro = serialize(_jsonish(row.get("j"), {}))
        if not intro:
            continue
        out.append({"creator_id": row["creator_id"], "username": row.get("username"),
                    "kit_slug": row.get("kit_slug"), "avatar_url": row.get("image_profile"),
                    "first_name": row.get("first_name"), "last_name": row.get("last_name"),
                    "email": row.get("email"), "approval_status": row.get("approval_status"), "intro": intro})
    return {"intros": out, "total": total}


# ---------------------------------------------------------------- captions (cron)

CAPTION_MAX_ATTEMPTS = 3
CAPTION_TAKES_PER_RUN = 10
CAPTION_MAX_BYTES = 20 * 1024 * 1024  # Gemini inline_data limit
CAPTION_RUN_BUDGET_SEC = 45
CAPTION_PROMPT = ("Transcribe exactly what the speaker says in this short video. Verbatim, plain text only, "
                  "no timestamps, no speaker labels, no quotes, at most 40 words. If nobody speaks, reply with "
                  "an empty line.")


def caption_model() -> str:
    return (os.getenv("GEMINI_CAPTION_MODEL") or "gemini-2.5-flash").strip()


def _gemini_key() -> str:
    return (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_AI_API_KEY") or "").strip()


def _clean_transcript(text: str) -> str:
    text = re.sub(r"\s+", " ", str(text or "")).strip().strip('"').strip()
    words = text.split()
    return " ".join(words[:40])


def transcribe_take(video_url: str, mime: Optional[str]) -> str:
    """Verbatim transcript of one take via Gemini generateContent (video inline, base64). Raises on failure."""
    import base64

    key = _gemini_key()
    if not key:
        raise RuntimeError("GEMINI_API_KEY not configured")
    resp = requests.get(video_url, timeout=30)
    if resp.status_code != 200 or not resp.content:
        raise RuntimeError(f"video download {resp.status_code}")
    if len(resp.content) > CAPTION_MAX_BYTES:
        raise RuntimeError("video too large for inline transcription")
    mime = mime if mime in VIDEO_MIMES else ("video/webm" if video_url.endswith(".webm") else "video/mp4")
    payload = {"contents": [{"role": "user", "parts": [
        {"inline_data": {"mime_type": mime, "data": base64.b64encode(resp.content).decode("ascii")}},
        {"text": CAPTION_PROMPT}]}],
        "generationConfig": {"temperature": 0, "maxOutputTokens": 200}}
    out = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{caption_model()}:generateContent",
                        headers={"Content-Type": "application/json", "x-goog-api-key": key}, json=payload, timeout=60)
    if out.status_code != 200:
        raise RuntimeError(f"gemini {out.status_code}: {out.text[:160]}")
    data = out.json() or {}
    parts = (((data.get("candidates") or [{}])[0] or {}).get("content") or {}).get("parts") or []
    return _clean_transcript(" ".join(str(p.get("text") or "") for p in parts if isinstance(p, dict)))


def run_captions(conn, max_takes: int = CAPTION_TAKES_PER_RUN, transcribe=None,
                 budget_sec: float = CAPTION_RUN_BUDGET_SEC) -> Dict[str, Any]:
    """Cron: transcribe takes of intros whose captions are pending. Each take gets up to 3 attempts (one
    immediate retry per run); an intro is 'done' when every take has a transcript (empty counts: nobody spoke),
    'failed' when a take ran out of attempts. Saves only if the intro wasn't re-recorded meanwhile."""
    import time

    transcribe = transcribe or transcribe_take
    ensure_tables(conn)
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("""SELECT creator_id, takes, updated_at FROM creator_intros WHERE captions_status = 'pending'
                   ORDER BY updated_at ASC LIMIT 25""")
    rows = [dict(r) for r in cur.fetchall()]
    conn.commit()
    started = time.monotonic()
    stats = {"intros": 0, "takes": 0, "done": 0, "failed": 0, "errors": 0}
    for row in rows:
        if stats["takes"] >= max_takes or time.monotonic() - started > budget_sec:
            break
        takes = [dict(t) for t in (_jsonish(row.get("takes"), []) or []) if isinstance(t, dict)]
        for t in takes:
            if t.get("transcript") is not None or int(t.get("caption_attempts") or 0) >= CAPTION_MAX_ATTEMPTS:
                continue
            if stats["takes"] >= max_takes or time.monotonic() - started > budget_sec:
                break
            stats["takes"] += 1
            for _try in range(2):  # one retry
                t["caption_attempts"] = int(t.get("caption_attempts") or 0) + 1
                try:
                    t["transcript"] = transcribe(t.get("video_url"), t.get("mime"))
                    break
                except Exception as err:
                    stats["errors"] += 1
                    print(f"[creator_intro] caption failed creator={row['creator_id']} take={t.get('n')}: {err}")
                    if t["caption_attempts"] >= CAPTION_MAX_ATTEMPTS:
                        break
        if all(t.get("transcript") is not None for t in takes):
            status = CAPTIONS_DONE
        elif all(t.get("transcript") is not None or int(t.get("caption_attempts") or 0) >= CAPTION_MAX_ATTEMPTS
                 for t in takes):
            status = CAPTIONS_FAILED
        else:
            status = CAPTIONS_PENDING
        cur.execute("""UPDATE creator_intros SET takes = %s::jsonb, captions_status = %s
                       WHERE creator_id = %s AND updated_at = %s AND captions_status = 'pending'""",
                    (json.dumps(takes), status, row["creator_id"], row["updated_at"]))
        conn.commit()
        stats["intros"] += 1
        if status == CAPTIONS_DONE:
            stats["done"] += 1
        elif status == CAPTIONS_FAILED:
            stats["failed"] += 1
    return stats
