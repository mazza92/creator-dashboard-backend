"""Daily IndexNow: changed brand pages since the last good run, plus the hub pages; nothing sent when nothing changed."""
import unittest
from datetime import datetime, timedelta, timezone

from services import indexnow_daily as IX

NOW = datetime(2026, 12, 9, 6, 17, tzinfo=timezone.utc)


class Cur:
    def __init__(self, conn):
        self.conn = conn
        self.row = None
        self.rows = []

    def execute(self, sql, params=None):
        self.conn.sql.append((sql, params))
        if "MAX(ran_at)" in sql:
            self.row = {"at": self.conn.last_run}
        elif "FROM pr_brands" in sql:
            self.rows = [{"slug": s} for s in self.conn.slugs]
        elif "INSERT INTO indexnow_runs" in sql:
            self.conn.logged.append(params)

    def fetchone(self):
        return self.row

    def fetchall(self):
        return self.rows


class Conn:
    def __init__(self, slugs, last_run=None):
        self.slugs, self.last_run, self.sql, self.logged = slugs, last_run, [], []

    def cursor(self, cursor_factory=None):
        return Cur(self)

    def commit(self):
        pass


class Res:
    def __init__(self, code):
        self.status_code = code


class IndexNowTests(unittest.TestCase):
    def test_submits_changed_brand_pages_and_hubs(self):
        sent = []
        conn = Conn(["sheglam", "alani-nu"], last_run=NOW - timedelta(days=1))
        out = IX.run(conn, now=NOW, post=lambda url, json=None, **k: sent.append(json) or Res(200))
        self.assertTrue(out["ok"])
        self.assertEqual(out["brand_pages"], 2)
        urls = sent[0]["urlList"]
        self.assertIn("https://newcollab.co/brand/sheglam", urls)
        self.assertIn("https://newcollab.co/directory", urls)
        self.assertEqual(sent[0]["keyLocation"], f"https://newcollab.co/{IX.KEY}.txt")
        since = next(p for q, p in conn.sql if "FROM pr_brands" in q)[0]
        self.assertEqual(since, NOW - timedelta(days=1) - timedelta(minutes=10))

    def test_first_run_looks_back_three_days(self):
        conn = Conn([], last_run=None)
        out = IX.run(conn, now=NOW, post=lambda *a, **k: Res(200))
        self.assertEqual(out["since"], (NOW - IX.FIRST_WINDOW).isoformat())
        self.assertEqual(out["submitted"], 0)  # nothing changed: nothing sent

    def test_rejected_submission_is_not_a_good_run(self):
        conn = Conn(["anua"], last_run=NOW - timedelta(days=1))
        out = IX.run(conn, now=NOW, post=lambda *a, **k: Res(403))
        self.assertFalse(out["ok"])
        self.assertFalse(conn.logged[-1][3])


if __name__ == "__main__":
    unittest.main()


class AttributionKeysTests(unittest.TestCase):
    def test_first_touch_keeps_referrer_and_cta(self):
        from routes.signup_attribution import clean
        got = clean({"referrer": "google.com", "landing": "/brand/anua", "cta": "brand_hero", "cta_page": "anua",
                     "utm_source": "tiktok", "evil": "x"})
        self.assertEqual(got["referrer"], "google.com")
        self.assertEqual(got["cta"], "brand_hero")
        self.assertEqual(got["cta_page"], "anua")
        self.assertNotIn("evil", got)
