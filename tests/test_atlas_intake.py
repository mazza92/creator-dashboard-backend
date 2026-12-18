"""Atlas intake: workers post observations, Atlas decides what is stored (services.atlas.intake, routes/atlas)."""
import os
import unittest
from unittest import mock

import psycopg2

from services.atlas import intake as I

SCHEMA = "atlas_intake_t"


def _conn():
    return psycopg2.connect(host=os.getenv("DB_HOST"), port=os.getenv("DB_PORT"), dbname=os.getenv("DB_NAME"),
                            user=os.getenv("DB_USER"), password=os.getenv("DB_PASSWORD") or None,
                            options=f"-c search_path={SCHEMA}")


class ValidateTests(unittest.TestCase):
    def test_needs_a_name_and_a_known_source(self):
        self.assertIn("error", I.validate({"website": "x.com"}, "meta_ads_library"))
        self.assertIn("error", I.validate({"brand_name": "X"}, "somewhere"))

    def test_junk_inbox_is_dropped_never_stored(self):
        item = I.validate({"brand_name": "Kaori", "website": "kaori.com",
                           "contact_email": "hello@sentry.zipify.com"}, "meta_ads_library")
        self.assertIsNone(item["contact_email"])
        self.assertIn("sentry.zipify.com", item["dropped_email"]["why"])

    def test_handles_are_normalized(self):
        item = I.validate({"brand_name": "Glow", "instagram_handle": "https://instagram.com/glow.co",
                           "tiktok_handle": "@glowco"}, "tiktok_radar")
        self.assertEqual((item["instagram_handle"], item["tiktok_handle"]), ("glow.co", "glowco"))


class IntakeDb(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            boot = psycopg2.connect(host=os.getenv("DB_HOST"), port=os.getenv("DB_PORT"),
                                    dbname=os.getenv("DB_NAME"), user=os.getenv("DB_USER"),
                                    password=os.getenv("DB_PASSWORD") or None)
        except Exception as err:
            raise unittest.SkipTest(f"no db: {err}")
        boot.autocommit = True
        boot.cursor().execute(f"""
            DROP SCHEMA IF EXISTS {SCHEMA} CASCADE; CREATE SCHEMA {SCHEMA}; SET search_path TO {SCHEMA};
            CREATE TABLE pr_brands (id serial PRIMARY KEY, brand_name text, slug text, website text, description text,
                contact_email text, email_status text, instagram_handle text, tiktok_handle text, hero_product text,
                logo_url text, category text, status text, source text, source_url text, discovered_at timestamptz,
                verified_contact boolean, accepting_pr boolean, micro_friendly boolean, notes text,
                created_at timestamptz, updated_at timestamptz);
        """)
        boot.close()

    @classmethod
    def tearDownClass(cls):
        c = _conn()
        c.autocommit = True
        c.cursor().execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        c.close()

    def setUp(self):
        self.conn = _conn()
        cur = self.conn.cursor()
        cur.execute("DROP TABLE IF EXISTS brand_sources; DELETE FROM pr_brands")
        cur.execute("""INSERT INTO pr_brands (brand_name, slug, website, contact_email, status, source)
                       VALUES ('Cooki Haircare', 'cooki-haircare', 'https://cookihaircare.com', 'pr@cooki.com',
                               'published', 'curated')""")
        self.conn.commit()

    def tearDown(self):
        self.conn.close()

    def _rows(self):
        cur = self.conn.cursor()
        cur.execute("SELECT brand_name, status, source, contact_email, email_status, verified_contact, description "
                    "FROM pr_brands ORDER BY id")
        return cur.fetchall()

    def test_new_brand_becomes_a_draft_and_a_known_one_only_gets_its_blanks_filled(self):
        out = I.submit_batch(self.conn, [
            {"brand_name": "Glow Lab", "website": "https://glowlab.co", "contact_email": "Creators@GlowLab.co",
             "idempotency_key": "k1"},
            {"brand_name": "Cookihaircare", "website": "https://us.cookihaircare.com",
             "contact_email": "info@cooki.com", "description": "Curl care for creators.", "idempotency_key": "k2"},
            {"brand_name": "Kaori", "website": "kaori.com", "contact_email": "x@sentry.zipify.com",
             "idempotency_key": "k3"},
            {"website": "noname.com"},
        ], "meta_ads_library")
        self.assertEqual(out["counts"], {"created": 2, "matched": 1, "rejected": 1})
        rows = self._rows()
        cooki = rows[0]
        self.assertEqual(cooki[3], "pr@cooki.com")                     # existing contact never overwritten
        self.assertEqual(cooki[6], "Curl care for creators.")          # blank description filled
        glow = rows[1]
        self.assertEqual(glow[:6], ("Glow Lab", "draft", "meta_ads_library", "creators@glowlab.co", "unverified",
                                    False))
        kaori = rows[2]
        self.assertIsNone(kaori[3])                                     # junk inbox dropped
        self.assertIn("sentry.zipify.com", out["results"][2]["dropped_email"])

    def test_retry_with_the_same_key_writes_nothing(self):
        first = I.submit_batch(self.conn, [{"brand_name": "Glow Lab", "website": "glowlab.co",
                                            "idempotency_key": "same"}], "meta_ads_library")
        again = I.submit_batch(self.conn, [{"brand_name": "Glow Lab", "website": "glowlab.co",
                                            "idempotency_key": "same"}], "meta_ads_library")
        self.assertEqual(again["results"][0]["outcome"], "replayed")
        self.assertEqual(again["results"][0]["brand_id"], first["results"][0]["brand_id"])
        self.assertEqual(len(self._rows()), 2)

    def test_a_commit_inside_the_ad_signal_step_never_500s_and_keeps_every_brand(self):
        """Dec 1 regression: the ad-signal table's first-use DDL committed mid-intake, wiping the savepoint;
        the rollback then raised and the whole batch was a 500 (one brand saved, the rest lost)."""
        def committing_signal(conn, brand_id, record):
            conn.commit()
            return None
        with mock.patch("services.meta_ads_signal.ensure_table"), \
                mock.patch("services.meta_ads_signal.save_from_scrape", side_effect=committing_signal):
            out = I.submit_batch(self.conn, [{"brand_name": "Japanese Taste", "website": "japanesetaste.com",
                                              "idempotency_key": "a"},
                                             {"brand_name": "Glow Lab", "website": "glowlab.co",
                                              "idempotency_key": "b"}], "meta_ads_library")
        self.assertEqual(out["counts"], {"created": 2})
        cur = self.conn.cursor()
        cur.execute("SELECT COUNT(*) FROM brand_sources")
        self.assertEqual(cur.fetchone()[0], 2)

    def test_a_failing_ad_signal_never_costs_the_brand(self):
        with mock.patch("services.meta_ads_signal.ensure_table"), \
                mock.patch("services.meta_ads_signal.save_from_scrape", side_effect=RuntimeError("boom")):
            out = I.submit_batch(self.conn, [{"brand_name": "Glow Lab", "website": "glowlab.co"},
                                             {"brand_name": "Other Co", "website": "other.co"}], "meta_ads_library")
        self.assertEqual(out["counts"], {"created": 2})

    def test_a_broken_insert_is_a_rejection_not_a_500(self):
        def wiped(cur, item, raw, source):
            cur.execute("RELEASE SAVEPOINT atlas_intake")  # wipe it like a stray commit would
            raise RuntimeError("boom")
        with mock.patch.object(I, "_insert", side_effect=wiped):
            out = I.submit_batch(self.conn, [{"brand_name": "Glow Lab", "website": "glowlab.co"}], "curated")
        self.assertEqual(out["results"][0]["outcome"], "rejected")
        out = I.submit_batch(self.conn, [{"brand_name": "Glow Lab", "website": "glowlab.co"}], "curated")
        self.assertEqual(out["counts"], {"created": 1})   # the connection is usable again

    def test_known_sites(self):
        self.assertEqual(I.known_sites(self.conn), ["cookihaircare.com"])


class RouteAuthTests(unittest.TestCase):
    def setUp(self):
        import app as app_module
        self.client = app_module.app.test_client()

    def test_needs_the_worker_key(self):
        with mock.patch.dict(os.environ, {"ATLAS_INTAKE_KEY": "secret"}):
            self.assertEqual(self.client.post("/api/atlas/intake", json={}).status_code, 401)
            self.assertEqual(self.client.post("/api/atlas/intake", json={}, headers={"X-Atlas-Key": "nope"})
                             .status_code, 401)
            self.assertEqual(self.client.get("/api/atlas/intake/known-sites").status_code, 401)
        os.environ.pop("ATLAS_INTAKE_KEY", None)
        self.assertEqual(self.client.post("/api/atlas/intake", json={}).status_code, 503)

    def test_posts_a_batch(self):
        with mock.patch.dict(os.environ, {"ATLAS_INTAKE_KEY": "secret"}), \
                mock.patch("routes.atlas._conn") as conn, \
                mock.patch("services.atlas.intake.submit_batch",
                           return_value={"results": [], "counts": {"created": 1}, "truncated": 0}) as submit:
            resp = self.client.post("/api/atlas/intake", headers={"X-Atlas-Key": "secret"},
                                    json={"source": "meta_ads_library", "brands": [{"brand_name": "Glow"}]})
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertEqual(submit.call_args.args[1:], ([{"brand_name": "Glow"}], "meta_ads_library"))
        conn.return_value.close.assert_called_once()


class ClientTests(unittest.TestCase):
    def test_posts_in_chunks_with_idempotency_keys(self):
        from services.atlas import client
        calls = []

        class Resp:
            def __init__(self, n):
                self.n = n

            def raise_for_status(self):
                pass

            def json(self):
                return {"results": [{"outcome": "created"}] * self.n}

        def post(url, json, headers, timeout):
            calls.append(json)
            return Resp(len(json["brands"]))
        brands = [{"brand_name": f"B{i}", "website": f"b{i}.com"} for i in range(150)]
        with mock.patch.dict(os.environ, {"NEWCOLLAB_API_BASE": "https://api.x", "ATLAS_INTAKE_KEY": "k"}):
            totals = client.post_brands(brands, "meta_ads_library", http=post)
        self.assertEqual([len(c["brands"]) for c in calls], [100, 50])
        self.assertTrue(calls[0]["brands"][0]["idempotency_key"].startswith("meta_ads_library:b0.com:"))
        self.assertEqual(totals["created"], 150)


class SignalTableBeforeSavepointTests(unittest.TestCase):
    """meta_ads_signal.ensure_table commits; it must run before the per-brand savepoints, never inside one."""

    def test_signal_table_is_ready_before_the_first_brand(self):
        from unittest import mock

        calls = []
        with mock.patch.object(I, "ensure_table", lambda conn: calls.append("intake_table")), \
                mock.patch("services.meta_ads_signal.ensure_table", lambda conn: calls.append("signal_table")), \
                mock.patch.object(I, "submit", lambda conn, raw, source: calls.append("submit") or
                                  {"outcome": "created"}):
            I.submit_batch(mock.MagicMock(), [{"brand_name": "A"}, {"brand_name": "B"}], "meta_ads_library")
        self.assertEqual(calls, ["intake_table", "signal_table", "submit", "submit"])

    def test_lost_savepoint_rejects_the_brand_instead_of_crashing(self):
        from unittest import mock

        conn = mock.MagicMock()
        cur = conn.cursor.return_value

        def execute(sql, *a):
            if sql.startswith("ROLLBACK TO SAVEPOINT"):
                raise RuntimeError('savepoint "atlas_intake" does not exist')
        cur.execute.side_effect = execute
        with mock.patch.object(I, "validate", lambda raw, source: {
                "brand_name": "A", "website": "a.com", "tiktok_handle": None, "idempotency_key": "k",
                "source_ref": None}), \
                mock.patch.object(I, "_seen", lambda cur, key: None), \
                mock.patch.object(I, "find_existing", lambda *a: None), \
                mock.patch.object(I, "_insert", mock.Mock(side_effect=ValueError("boom"))):
            out = I.submit(conn, {"brand_name": "A"}, "meta_ads_library")
        self.assertEqual(out["outcome"], "rejected")
        conn.rollback.assert_called_once()


class MarketAndRankTests(unittest.TestCase):
    """Dec 18 2026: Shopify intake carries where the store sells and its Tranco rank."""

    def test_regions_and_rank_are_kept_and_cleaned(self):
        from services.atlas.intake import validate
        item = validate({"brand_name": "Glow", "website": "https://glow.com", "regions": ["UK", " "],
                         "web_rank": "45000"}, "shopify")
        self.assertEqual((item["regions"], item["web_rank"]), (["UK"], 45000))
        bare = validate({"brand_name": "Glow", "regions": "UK", "web_rank": "n/a"}, "shopify")
        self.assertEqual((bare["regions"], bare["web_rank"]), (None, None))
