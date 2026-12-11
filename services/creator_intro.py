"""Creator intro video: a 30-second intro recorded as 3 takes of up to 10 s, from a script we write for them.

Why (Dec 2026): brands decide in seconds whether a creator can talk to camera. A short intro at the top of the
kit (/kit/<slug>) answers that before they scroll; admins see it when approving; pitches mention it.

Takes (the script, template-based, no LLM):
  1 "Say hi"          face to camera: name, niche, city
  2 "Show a product"  a product they own close to the camera
  3 "Your offer"      formats they film, starting rate when set, "send me a brief"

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
MAX_SAY_WORDS = 25
MAX_CAPTION = 28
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

def ensure_tables(conn) -> None:
    global _READY
    if _READY:
        return
    cur = conn.cursor()
    cur.execute("""CREATE TABLE IF NOT EXISTS creator_intros (
        creator_id INT PRIMARY KEY,
        takes JSONB NOT NULL DEFAULT '[]'::jsonb,
        thumb_url TEXT,
        script JSONB,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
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


def serialize(row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """DB row -> the contract's Intro."""
    if not row:
        return None
    takes = []
    for t in _jsonish(row.get("takes"), []) or []:
        if not isinstance(t, dict) or not t.get("video_url"):
            continue
        takes.append({"n": t.get("n"), "video_url": t.get("video_url"), "poster_url": t.get("poster_url"),
                      "mime": t.get("mime"), "duration_ms": t.get("duration_ms"), "caption": t.get("caption") or ""})
    if len(takes) < TAKE_COUNT:
        return None
    takes.sort(key=lambda t: int(t.get("n") or 0))
    updated = row.get("updated_at")
    return {"takes": takes, "thumb_url": row.get("thumb_url"),
            "updated_at": updated.isoformat() if hasattr(updated, "isoformat") else updated}


def load_intro(cur, creator_id: int) -> Optional[Dict[str, Any]]:
    """Read-only (no DDL): the creator's Intro or None. Safe on a database without the table."""
    if not creator_id or not _table_ready(cur):
        return None
    cur.execute("SELECT takes, thumb_url, updated_at FROM creator_intros WHERE creator_id = %s", (creator_id,))
    row = cur.fetchone()
    if row is not None and not isinstance(row, dict):
        row = {"takes": row[0], "thumb_url": row[1], "updated_at": row[2]}
    return serialize(row)


def load_intros(cur, creator_ids: Iterable[int]) -> Dict[int, Dict[str, Any]]:
    """{creator_id: Intro} for a list of creators (admin queue)."""
    ids = sorted({int(i) for i in creator_ids if i})
    if not ids or not _table_ready(cur):
        return {}
    cur.execute("SELECT creator_id, takes, thumb_url, updated_at FROM creator_intros WHERE creator_id = ANY(%s)",
                (ids,))
    out = {}
    for row in cur.fetchall():
        if not isinstance(row, dict):
            row = {"creator_id": row[0], "takes": row[1], "thumb_url": row[2], "updated_at": row[3]}
        intro = serialize(row)
        if intro:
            out[int(row["creator_id"])] = intro
    return out


def has_intro(conn, creator_id: int) -> bool:
    """Never raises: used right before a pitch leaves."""
    try:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        return load_intro(cur, creator_id) is not None
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        return False


# ---------------------------------------------------------------- script

_FORMAT_WORDS = {
    "ugc videos": "UGC videos", "product stills": "product photos", "unboxings": "unboxings",
    "voiceovers": "voiceovers", "ootd / try-on": "try-ons", "grwm": "get-ready-with-me videos",
    "vlog / day-in-life": "day-in-the-life videos", "tutorials": "how-to videos", "reviews": "honest reviews",
    "testimonials": "testimonials", "hauls": "hauls", "routines": "routines", "lookbook stills": "lookbook photos",
    "talking-head": "talking-head videos",
}

# (keywords, niche word, product line, caption 2, tip 2)
_PRODUCT_ANGLES = [
    (("skin", "beauty", "makeup", "cosmetic"), "beauty",
     "I make {niche} videos that show the texture up close, like this {thing}.", "Textures, up close",
     "Hold it 20 cm from the lens and let the camera refocus before you talk."),
    (("hair",), "haircare", "I make haircare videos that show real results, like with this {thing}.",
     "Real results, up close", "Face a window so the product and your hair catch the light."),
    (("fashion", "style", "cloth", "apparel", "jewel", "accessor"), "fashion",
     "I make fashion videos that show fit and movement, like this {thing}.", "Fit, fabric, movement",
     "Step back so the piece is in frame, then turn once slowly."),
    (("food", "drink", "cook", "bever", "snack", "coffee"), "food",
     "I make food videos that make people hungry, like with this {thing}.", "Made to make you hungry",
     "Film near a window and keep the product label facing the lens."),
    (("fit", "sport", "gym", "wellness", "health", "yoga"), "fitness",
     "I make fitness videos that show products in real workouts, like this {thing}.", "In real workouts",
     "Hold the product steady for a full second so it reads on a phone screen."),
    (("tech", "gadget", "gaming", "electronic"), "tech",
     "I make tech videos that explain things simply, like this {thing}.", "Tech, made simple",
     "Wipe the lens and tilt the product so the screen doesn't reflect."),
    (("home", "interior", "decor", "clean", "kitchen"), "home",
     "I make home videos that show how things fit real life, like this {thing}.", "How it fits real life",
     "Turn on a lamp behind the camera so the product isn't in shadow."),
    (("pet", "dog", "cat"), "pet",
     "I make pet videos with real reactions, like with this {thing}.", "Real pet reactions",
     "Have a treat ready: a pet glancing at the camera sells it."),
    (("baby", "parent", "mom", "mum", "family", "kid"), "family",
     "I make family videos that show products in daily life, like this {thing}.", "In real family life",
     "Film at eye level in a tidy corner, product close to the lens."),
    (("travel",), "travel", "I make travel videos that show what's worth packing, like this {thing}.",
     "Worth packing", "Film by a window with your bag or suitcase in frame."),
]
_THINGS = {"beauty": "serum", "haircare": "hair oil", "fashion": "piece", "food": "snack", "fitness": "bottle",
           "tech": "gadget", "home": "find", "pet": "toy", "family": "favourite", "travel": "find"}
_GENERIC_ANGLE = (None, "", "I make videos that show products up close and in real use, like this {thing}.",
                  "Products, up close", "Hold it 20 cm from the lens and let the camera refocus before you talk.")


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


def _angle(niche: str):
    low = (niche or "").lower()
    for row in _PRODUCT_ANGLES:
        if any(k in low for k in row[0]):
            return row
    return _GENERIC_ANGLE


def _niche_word(niche: str) -> str:
    """'Beauty & Skincare' -> 'skincare' when 'skin' is in it, else the first word of the niche, lowercased."""
    low = (niche or "").lower()
    if "skin" in low:
        return "skincare"
    first = re.split(r"\s*(?:&|/|,| and )\s*", low)[0].strip()
    return first if 0 < len(first) <= 20 else ""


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


def _formats(profile: Dict[str, Any]) -> List[str]:
    theme = profile.get("kit_theme") if isinstance(profile.get("kit_theme"), dict) else {}
    out = []
    for row in theme.get("services") or []:
        title = str((row or {}).get("title") or "").strip() if isinstance(row, dict) else ""
        if not title:
            continue
        word = _FORMAT_WORDS.get(title.lower(), title if title.isupper() else title.lower())
        if word not in out and len(word) <= 28:
            out.append(word)
    return out[:2]


def starting_rate(profile: Dict[str, Any]) -> int:
    rates = []
    for k in ("rates_reel", "rates_tiktok", "rates_photo"):
        try:
            v = int(float(profile.get(k) or 0))
        except (TypeError, ValueError):
            v = 0
        if v > 0:
            rates.append(v)
    return min(rates) if rates else 0


def _words(text: str, limit: int = MAX_SAY_WORDS) -> str:
    parts = text.split()
    if len(parts) <= limit:
        return text
    return " ".join(parts[:limit]).rstrip(",;") + "."


def _cap(text: str, limit: int = MAX_CAPTION) -> str:
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def build_script(profile: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """The 3-take script from what we know about the creator. Every field falls back when missing."""
    profile = dict(profile or {})
    if isinstance(profile.get("kit_theme"), str):
        profile["kit_theme"] = _jsonish(profile["kit_theme"], {})
    name = _first_name(profile)
    niches = _niches(profile)
    main = niches[0] if niches else ""
    niche_word = _niche_word(main)
    place = _place(profile)
    formats = _formats(profile)
    rate = starting_rate(profile)

    # 1. Say hi
    who = f"a {niche_word} UGC creator" if niche_word else "a UGC creator"
    if niche_word and niche_word[0] in "aeiou":
        who = f"an {niche_word} UGC creator"
    hi = f"Hi, I'm {name}, {who}" if name else f"Hi, I'm {who}"
    hi += f" in {place}." if place else "."
    cap1 = f"Hi, I'm {name} 👋" if name and len(name) <= 18 else "Hi there 👋"

    # 2. Show a product
    angle = _angle(main)
    word = angle[1] or ""
    thing = _THINGS.get(word, "product")
    line2 = angle[2].format(niche=niche_word or word or "", thing=thing).replace("  ", " ")

    # 3. Your offer
    if len(formats) >= 2:
        film = f"I film {formats[0]} and {formats[1]}"
    elif formats:
        film = f"I film {formats[0]}"
    else:
        film = "I film short videos brands can post or run as ads"
    if rate:
        line3 = f"{film}, from ${rate:,}. Examples are below, send me a brief."
        cap3 = _cap(f"From ${rate:,} · send a brief")
    else:
        line3 = f"{film}. Rates and examples are below, send me a brief."
        cap3 = "Send me a brief"

    return {"takes": [
        {"n": 1, "title": "Say hi", "say": _words(hi),
         "tip": "Face a window, phone at eye level, and smile before you start talking.", "caption": _cap(cap1)},
        {"n": 2, "title": "Show a product", "say": _words(line2), "tip": angle[4], "caption": _cap(angle[3])},
        {"n": 3, "title": "Your offer", "say": _words(line3),
         "tip": "Look straight into the lens for the last line, then hold still for a second.",
         "caption": cap3},
    ]}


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
    """Validate, store (replacing any previous intro), then remove the previous files best-effort."""
    clean = validate_takes(creator_id, takes, thumb_url)
    script = script_for(conn, creator_id)
    captions = {t["n"]: t.get("caption") or "" for t in script["takes"]}
    for t in clean:
        t["caption"] = captions.get(t["n"], "")
    ensure_tables(conn)
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("SELECT takes, thumb_url FROM creator_intros WHERE creator_id = %s FOR UPDATE", (creator_id,))
    previous = cur.fetchone()
    cur.execute("""INSERT INTO creator_intros (creator_id, takes, thumb_url, script, created_at, updated_at)
                   VALUES (%s, %s::jsonb, %s, %s::jsonb, NOW(), NOW())
                   ON CONFLICT (creator_id) DO UPDATE SET takes = EXCLUDED.takes, thumb_url = EXCLUDED.thumb_url,
                       script = EXCLUDED.script, updated_at = NOW()
                   RETURNING takes, thumb_url, updated_at""",
                (creator_id, json.dumps(clean), thumb_url or None, json.dumps(script)))
    row = cur.fetchone()
    # Onboarding: a creator who already picked their niches (step 3) but had no intro was held back from
    # review; the intro is the last thing missing, so it submits them now (same fields step 3 sets).
    cur.execute("""UPDATE creators
                   SET approval_status = 'pending', waitlist_joined_at = COALESCE(waitlist_joined_at, NOW())
                   WHERE id = %s AND (approval_status IS NULL OR BTRIM(approval_status) = '')
                     AND creator_niches IS NOT NULL AND COALESCE(array_length(creator_niches, 1), 0) > 0
                   RETURNING id""", (creator_id,))
    submitted = bool(cur.fetchone())
    conn.commit()
    if previous:
        old = set(_row_paths(previous.get("takes"), previous.get("thumb_url"), creator_id))
        new = set(_row_paths(clean, thumb_url, creator_id))
        delete_objects(old - new)
    out = serialize(row)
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


def intro_required_for(conn, user_id: int) -> bool:
    """Onboarding gate: a creator not yet submitted for review (approval_status empty) must have a complete intro.

    Already-submitted / approved creators never are. Never raises: an error reads as 'not required'."""
    try:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("SELECT id, approval_status FROM creators WHERE user_id = %s", (user_id,))
        row = cur.fetchone()
        if not row:
            return False
        if str(row.get("approval_status") or "").strip():
            return False
        return load_intro(cur, row["id"]) is None
    except Exception as err:
        print(f"[creator_intro] intro gate check failed user={user_id}: {err}")
        try:
            conn.rollback()
        except Exception:
            pass
        return False
