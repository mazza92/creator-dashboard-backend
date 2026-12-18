"""Dec 18 2026 outage: brand_tags ran "ALTER TABLE pr_brands ADD COLUMN IF NOT EXISTS match_niches" every 5 minutes.
The ALTER takes pr_brands' exclusive lock before checking; once it waited 100 s behind a reader, every brand query
queued behind it and the connection pool ran out. These tests keep DDL on hot tables lock-free when nothing is
missing, and bounded when something is."""
import os
import re
import unittest

from services import db_ddl


class FakeCursor:
    def __init__(self, columns=(), indexes=()):
        self.columns, self.indexes, self.sql, self._last = set(columns), set(indexes), [], None

    def execute(self, sql, params=None):
        if "FROM pg_attribute" in sql:
            self._last = (1,) if params[1] in self.columns else None
        elif "to_regclass" in sql:
            self._last = (params[0] if params[0].split(".")[-1] in self.indexes else None,)
        else:
            self.sql.append(sql)

    def fetchone(self):
        return self._last


class EnsureColumns(unittest.TestCase):
    DDL = """ALTER TABLE pr_brands ADD COLUMN IF NOT EXISTS match_niches TEXT[];
             CREATE INDEX IF NOT EXISTS pr_brands_match_niches_idx ON pr_brands USING GIN (match_niches);"""

    def test_nothing_runs_when_column_and_index_exist(self):
        cur = FakeCursor(columns={"match_niches"}, indexes={"pr_brands_match_niches_idx"})
        db_ddl.ensure_columns(cur, self.DDL)
        self.assertEqual(cur.sql, [])

    def test_missing_column_runs_with_a_lock_timeout(self):
        cur = FakeCursor(indexes={"pr_brands_match_niches_idx"})
        db_ddl.ensure_columns(cur, self.DDL)
        self.assertEqual(len(cur.sql), 1)
        self.assertTrue(cur.sql[0].startswith("SET LOCAL lock_timeout = '5s';"))
        self.assertIn("ADD COLUMN IF NOT EXISTS match_niches", cur.sql[0])
        self.assertNotIn("CREATE INDEX", cur.sql[0])
        self.assertTrue(cur.sql[0].endswith("SET LOCAL lock_timeout TO DEFAULT"))

    def test_missing_index_is_guarded_too(self):
        cur = FakeCursor()
        db_ddl.ensure_index(cur, "CREATE INDEX IF NOT EXISTS x_idx ON t (a)")
        self.assertTrue(cur.sql[0].startswith("SET LOCAL lock_timeout"))


class NoRawDdlOnHotTables(unittest.TestCase):
    """A hot table's ADD COLUMN must go through db_ddl.ensure_columns, never a bare cursor.execute."""

    HOT = ("pr_brands", "creators", "users", "polly_autopilot_queue")

    def test_no_bare_alter_on_hot_tables(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        offenders = []
        for base in ("services", "routes"):
            for dirpath, _dirs, files in os.walk(os.path.join(root, base)):
                for name in files:
                    if not name.endswith(".py"):
                        continue
                    path = os.path.join(dirpath, name)
                    text = open(path, encoding="utf-8").read()
                    for m in re.finditer(r"(\w+)\.execute\(\s*(?:f?\"\"\"|f?\"|f?')\s*ALTER TABLE (\w+) ADD COLUMN", text):
                        if m.group(2) in self.HOT:
                            offenders.append(f"{os.path.relpath(path, root)}: {m.group(2)}")
        self.assertEqual(offenders, [], "use services.db_ddl.ensure_columns for these")


@unittest.skipUnless(os.getenv("DB_HOST"), "needs the test database")
class RealDatabase(unittest.TestCase):
    def test_guarded_sql_runs_on_postgres(self):
        import psycopg2
        conn = psycopg2.connect(host=os.getenv("DB_HOST"), port=os.getenv("DB_PORT"), dbname=os.getenv("DB_NAME"),
                                user=os.getenv("DB_USER"), password=os.getenv("DB_PASSWORD") or None)
        try:
            cur = conn.cursor()
            cur.execute("CREATE TEMP TABLE ddl_probe (id INT)")
            db_ddl.ensure_columns(cur, "ALTER TABLE ddl_probe ADD COLUMN IF NOT EXISTS note TEXT")
            cur.execute("SHOW lock_timeout")
            self.assertEqual(cur.fetchone()[0], "0")  # reset after the DDL
            cur.execute("SELECT note FROM ddl_probe")
        finally:
            conn.rollback()
            conn.close()
