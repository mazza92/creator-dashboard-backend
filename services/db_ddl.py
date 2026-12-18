"""Runtime 'make sure this index exists' without the lock.

``CREATE INDEX IF NOT EXISTS`` takes a SHARE lock on the table *before* it checks whether the index exists. On a
busy table that waits behind every uncommitted write, and requests that call each other (Polly's chat turn calls
the pitch writer) can end up waiting on themselves until the statement timeout: a 140s first Polly turn on
Nov 5. Look the index up first (no lock); only build it when it's really missing.
"""

import re

_NAME = re.compile(r"CREATE\s+(?:UNIQUE\s+)?INDEX\s+IF\s+NOT\s+EXISTS\s+([A-Za-z0-9_\.\"]+)", re.I)


# Dec 18 2026: when a column or index really is missing, the DDL still needs the table lock. Give up after
# LOCK_TIMEOUT instead of queueing every reader behind it (a 100 s "ADD COLUMN IF NOT EXISTS match_niches" on
# pr_brands exhausted the connection pool and took the API down for a minute). The caller retries on its next run.
LOCK_TIMEOUT = "5s"


def _guarded(sql: str) -> str:
    return f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'; {sql}; SET LOCAL lock_timeout TO DEFAULT"


def _index_exists(cursor, ddl: str) -> bool:
    m = _NAME.search(ddl or "")
    if not m:
        return False
    name = m.group(1).strip('"')
    cursor.execute("SELECT to_regclass(%s) AS reg", (name if "." in name else f"public.{name}",))
    row = cursor.fetchone()
    exists = (row.get("reg") if isinstance(row, dict) else (row[0] if row else None)) if row else None
    return bool(exists)


def ensure_index(cursor, ddl: str) -> None:
    if _index_exists(cursor, ddl):
        return
    cursor.execute(_guarded(ddl.strip().rstrip(";")))


# ``ALTER TABLE t ADD COLUMN IF NOT EXISTS c`` takes the table's ACCESS EXCLUSIVE lock *before* checking whether the
# column exists. Queued behind any open reader, it then blocks every later reader of that table until it times
# out: Polly's first brand matches took 72-117s on Nov 6 while a paid-gigs request waited to "add" listing_brief to
# opportunities. Look the columns up first (no lock) and only alter when one is really missing.
_ADD_COL = re.compile(
    r"ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?([A-Za-z0-9_\.\"]+)((?:\s*,?\s*ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\s+"
    r"[A-Za-z0-9_\"]+[^,;]*)+)", re.I)
_COL_NAME = re.compile(r"ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\s+([A-Za-z0-9_\"]+)", re.I)


def _missing(cursor, table: str, column: str) -> bool:
    """Resolve the table the way the ALTER would (search_path), then look the column up in the catalog."""
    cursor.execute(
        "SELECT 1 FROM pg_attribute WHERE attrelid = to_regclass(%s) AND attname = %s AND NOT attisdropped",
        (table, column.strip('"')))
    return cursor.fetchone() is None


def ensure_columns(cursor, ddl: str, params=None) -> None:
    """Run DDL holding ``ADD COLUMN IF NOT EXISTS`` only when a column it adds is missing.

    Other statements in the same block (CREATE TABLE IF NOT EXISTS, CREATE INDEX…) still run."""
    statements = [s for s in (ddl or "").split(";") if s.strip()]
    keep = []
    locking = False
    for stmt in statements:
        m = _ADD_COL.search(stmt)
        if m and not any(_missing(cursor, m.group(1), c) for c in _COL_NAME.findall(m.group(2))):
            continue
        if _NAME.search(stmt) and _index_exists(cursor, stmt):
            continue  # CREATE INDEX IF NOT EXISTS takes a SHARE lock before checking: skip it when it's there
        locking = locking or bool(m or _NAME.search(stmt))
        keep.append(stmt)
    if not keep:
        return
    sql = ";".join(keep)
    if locking:
        sql = _guarded(sql)
    if params is None:
        cursor.execute(sql)
    else:
        cursor.execute(sql, params)
