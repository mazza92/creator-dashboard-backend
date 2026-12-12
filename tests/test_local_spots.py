"""Local pitching: spots near a creator, the welcome tour's city, the free allowance, spots becoming local brands,
enrichment and the shipped bundle."""

import gzip
import json
import os
import tempfile
import unittest
import unittest.mock
from datetime import datetime, timedelta, timezone

import psycopg2

from services import local_pitch as lp
from services import local_spots as ls

SCHEMA = "local_spots_t"
DDL = f"""
DROP SCHEMA IF EXISTS {SCHEMA} CASCADE;
CREATE SCHEMA {SCHEMA};
SET search_path TO {SCHEMA};
CREATE TABLE users (id SERIAL PRIMARY KEY, first_name TEXT, country TEXT);
CREATE TABLE creators (id SERIAL PRIMARY KEY, user_id INTEGER, username TEXT, kit_slug TEXT, niche TEXT,
                       creator_niches JSONB, country TEXT, rates_reel NUMERIC, rates_tiktok NUMERIC, rates_photo NUMERIC,
                       rates_gifted BOOLEAN, unlocks_tier TEXT, subscription_tier TEXT, social_follower_count INTEGER,
                       social_platform TEXT, shipping_address JSONB);
CREATE TABLE pr_brands (id SERIAL PRIMARY KEY, brand_name VARCHAR UNIQUE NOT NULL, website VARCHAR, logo_url VARCHAR,
                        cover_image_url VARCHAR, contact_email VARCHAR, instagram_handle VARCHAR, category VARCHAR,
                        description TEXT, regions JSONB, status VARCHAR, source VARCHAR, created_at TIMESTAMP,
                        updated_at TIMESTAMP, discovered_at TIMESTAMP, responses_received INTEGER NOT NULL DEFAULT 0);
"""


def _conn():
    return psycopg2.connect(host=os.getenv("DB_HOST"), port=os.getenv("DB_PORT"), dbname=os.getenv("DB_NAME"),
                            user=os.getenv("DB_USER"), password=os.getenv("DB_PASSWORD") or None,
                            options=f"-c search_path={SCHEMA}")


def spot(i, **kw):
    base = {"source_id": f"ov{i}", "name": f"Spot {i}", "category": "spa", "subtype": "day_spa", "metro": "new_york",
            "locality": "Brooklyn", "region": "NY", "country": "US", "address": f"{i} Bedford Ave", "postcode": "11211",
            "lat": 40.714 + i * 0.001, "lng": -73.961, "website": f"https://spot{i}.com", "email": f"hello@spot{i}.com",
            "instagram": None, "facebook": None, "phone": None, "confidence": 0.9}
    base.update(kw)
    return base


class LocalSpotsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            boot = psycopg2.connect(host=os.getenv("DB_HOST"), port=os.getenv("DB_PORT"),
                                    dbname=os.getenv("DB_NAME"), user=os.getenv("DB_USER"),
                                    password=os.getenv("DB_PASSWORD") or None)
        except Exception as err:
            raise unittest.SkipTest(f"no db: {err}")
        boot.autocommit = True
        boot.cursor().execute(DDL)
        boot.close()

    @classmethod
    def tearDownClass(cls):
        try:
            c = _conn()
            c.autocommit = True
            c.cursor().execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
            c.close()
        except Exception:
            pass

    def setUp(self):
        ls._SCHEMA_READY = ls._PITCH_LOG_READY = False
        ls._LOCALITY_CACHE.clear()
        self.conn = _conn()
        cur = self.conn.cursor()
        cur.execute("""DROP TABLE IF EXISTS local_spots, local_pitches, local_meta;
                       TRUNCATE users, creators, pr_brands RESTART IDENTITY;
                       INSERT INTO users (first_name, country) VALUES ('Mazza', 'US');
                       INSERT INTO creators (user_id, username, niche, rates_reel, rates_gifted, social_follower_count,
                                             social_platform, shipping_address)
                       VALUES (1, 'mahery', 'Beauty', 52, TRUE, 2800, 'tiktok', '{"city": "Brooklyn"}');""")
        self.conn.commit()
        ls.ensure_schema(self.conn)
        ls.ensure_pitch_log(self.conn)
        ls.upsert_spots(self.conn, [spot(1), spot(2, category="salon", subtype="nail_salon"),
                                    spot(3, category="restaurant", subtype="thai_restaurant", email=None),
                                    spot(4, email=None, website=None, instagram="https://instagram.com/spot4"),
                                    spot(5, locality="Bronx", lat=40.85, lng=-73.86)])

    def tearDown(self):
        self.conn.close()

    def place(self):
        return ls.creator_place(self.conn, 1)

    def test_category_mapping(self):
        self.assertEqual(ls.map_category("wellness_service", "medical_spa"), "spa")
        self.assertEqual(ls.map_category("personal_or_beauty_service", "nail_salon"), "salon")
        self.assertEqual(ls.map_category("restaurant", "thai_restaurant"), "restaurant")
        self.assertEqual(ls.map_category("casual_eatery", "ice_cream_shop"), "cafe")
        self.assertEqual(ls.map_category("fitness_studio", "pilates_studio"), "fitness")
        self.assertEqual(ls.map_category("fashion_and_apparel_store", "clothing_store"), "boutique")
        self.assertIsNone(ls.map_category("fashion_and_apparel_store", "eyewear_store"))
        self.assertIsNone(ls.map_category("real_estate_service", "real_estate_agent"))

    def test_tour_city_country_and_nearby_counts(self):
        p = self.place()
        self.assertEqual(p["country"], "US")
        self.assertEqual(p["city_hint"], "Brooklyn")
        self.assertTrue(ls.summary(self.conn, p)["tour"])
        self.assertEqual(ls.city_suggestions(self.conn, "bro", "US"), [])  # 2 reachable: below what we promise
        ls.upsert_spots(self.conn, [spot(8)])
        ls._LOCALITY_CACHE.clear()  # cached 10 minutes in production
        sug = ls.city_suggestions(self.conn, "bro", "US")
        self.assertEqual(sug[0]["city"], "Brooklyn")
        self.assertEqual(sug[0]["spots"], 3)  # reachable by email only (spot 3 has none yet, spot 4 is DM-only)
        saved = ls.save_location(self.conn, 1, country="United States", city="Brooklyn")
        self.assertEqual((saved["metro"], saved["covered"], saved["country"]), ("new_york", True, "US"))
        found = ls.search(self.conn, self.place())
        names = [s["name"] for s in found["spots"]]
        self.assertNotIn("Spot 5", names)  # the Bronx is too far
        self.assertEqual(set(names[:3]), {"Spot 1", "Spot 2", "Spot 8"})  # beauty: reachable spas and salons first
        self.assertEqual(found["counts"], {"spa": 2, "salon": 1})
        dm = next(s for s in found["spots"] if s["name"] == "Spot 4")
        self.assertTrue(dm["dm_only"])
        ls.mark_tour_seen(self.conn, 1)
        self.assertFalse(ls.summary(self.conn, self.place())["tour"])

    def test_city_we_dont_cover_is_saved_and_the_card_waits(self):
        saved = ls.save_location(self.conn, 1, country="FR", city="Lyon")
        self.assertFalse(saved["covered"])
        s = ls.summary(self.conn, self.place())
        self.assertEqual((s["city"], s["covered"], s["reachable"], s["card"]), ("Lyon", False, 0, False))

    def test_hiding_the_card(self):
        ls.upsert_spots(self.conn, [spot(6), spot(7)])
        ls.save_location(self.conn, 1, country="US", city="Brooklyn")
        self.assertTrue(ls.summary(self.conn, self.place())["card"])
        ls.hide_card(self.conn, 1)
        self.assertFalse(ls.summary(self.conn, self.place())["card"])
        later = datetime.now(timezone.utc) + timedelta(days=15)
        self.assertTrue(ls.summary(self.conn, self.place(), now=later)["card"])

    def test_free_allowance_and_promotion_to_a_hidden_local_brand(self):
        p = self.place()
        self.assertEqual(ls.allowance(self.conn, p)["free_left"], 3)
        s1 = ls.load_spot(self.conn, 1)
        bid = ls.promote(self.conn, s1)
        cur = self.conn.cursor()
        cur.execute("SELECT brand_name, status, source, contact_email FROM pr_brands WHERE id = %s", (bid,))
        self.assertEqual(cur.fetchone(), ("Spot 1", "local", "local", "hello@spot1.com"))
        self.assertTrue(ls.record_pitch(self.conn, 1, s1, bid, "both"))
        self.assertFalse(ls.record_pitch(self.conn, 1, s1, bid, "both"))  # redrafting the same spot is free
        self.assertEqual(ls.allowance(self.conn, p)["free_left"], 2)
        self.assertEqual(ls.promote(self.conn, ls.load_spot(self.conn, 1)), bid)  # one row per spot
        # A second spot with a taken name gets its neighbourhood.
        cur.execute("UPDATE local_spots SET name = 'Spot 1' WHERE id = 2")
        self.conn.commit()
        bid2 = ls.promote(self.conn, ls.load_spot(self.conn, 2))
        cur.execute("SELECT brand_name FROM pr_brands WHERE id = %s", (bid2,))
        self.assertEqual(cur.fetchone()[0], "Spot 1 (Brooklyn)")
        cur.execute("UPDATE creators SET unlocks_tier = 'pro'")
        self.conn.commit()
        self.assertTrue(ls.allowance(self.conn, self.place())["pro"])

    def test_enrichment_keeps_real_images_and_finds_an_email(self):
        def images(url):
            if "spot3" in url:
                return {"logo_url": "https://www.google.com/s2/favicons?domain=spot3.com", "cover_image_url": None}
            return {"logo_url": f"{url}/logo.png", "cover_image_url": f"{url}/og.jpg"}
        out = ls.enrich_batch(self.conn, limit=10, images=images, email_finder=lambda url: "Book@spot3.com",
                              workers=2)
        self.assertEqual(out["enriched"], 4)  # spot 4 has no website
        s3, s1 = ls.load_spot(self.conn, 3), ls.load_spot(self.conn, 1)
        self.assertIsNone(s3["logo_url"])  # a generic favicon is not a logo
        self.assertEqual((s3["contact_email"], s3["contact_source"]), ("book@spot3.com", "website"))
        self.assertEqual((s1["image_url"], s1["contact_source"]), ("https://spot1.com/og.jpg", "open_data"))
        self.assertEqual(ls.enrich_batch(self.conn, images=images, email_finder=lambda u: "")["enriched"], 0)

    def test_a_hanging_site_no_longer_blocks_the_batch(self):
        import threading
        release = threading.Event()

        def images(url):
            if "spot2" in url:
                release.wait(5)  # never finishes inside the budget
            return {"logo_url": f"{url}/logo.png", "cover_image_url": f"{url}/og.jpg"}
        try:
            out = ls.enrich_batch(self.conn, limit=10, images=images, email_finder=lambda url: "", workers=4,
                                  budget=0.5)
        finally:
            release.set()
        self.assertEqual((out["enriched"], out["timed_out"]), (4, 1))
        s2, s1 = ls.load_spot(self.conn, 2), ls.load_spot(self.conn, 1)
        self.assertIsNotNone(s2["enriched_at"])  # marked, so the next run moves on
        self.assertIsNone(s2["image_url"])
        self.assertEqual(s1["image_url"], "https://spot1.com/og.jpg")
        self.assertEqual(ls.enrich_batch(self.conn, images=images, email_finder=lambda u: "")["enriched"], 0)

    def test_a_run_that_froze_is_given_up_after_an_hour(self):
        # Simulate a run that marked its spots 'trying' and then froze (nothing saved).
        cur = self.conn.cursor()
        cur.execute("""UPDATE local_spots SET contact_source = 'trying', updated_at = NOW() - INTERVAL '2 hours'
                       WHERE id IN (1, 2)""")
        self.conn.commit()
        calls = []

        def images(url):
            calls.append(url)
            return {"logo_url": None, "cover_image_url": None}
        out = ls.enrich_batch(self.conn, limit=10, images=images, email_finder=lambda u: "", workers=2)
        self.assertFalse(any("spot1" in c or "spot2" in c for c in calls))  # never retried
        s1, s2 = ls.load_spot(self.conn, 1), ls.load_spot(self.conn, 2)
        self.assertIsNotNone(s2["enriched_at"])
        self.assertEqual((s2["contact_source"], s2["contact_email"]), ("open_data", "hello@spot2.com"))
        self.assertIsNone(s1["image_url"])
        self.assertTrue(any("spot3" in c for c in calls))  # the others still run
        self.assertEqual(out["enriched"], len(calls))
        self.assertNotEqual(ls.load_spot(self.conn, 3)["contact_source"], "trying")

    def test_bundle_loads_once_per_version(self):
        with tempfile.NamedTemporaryFile(suffix=".jsonl.gz", delete=False) as fh:
            fh.write(gzip.compress("\n".join(json.dumps(spot(i)) for i in (10, 11)).encode()))
        try:
            self.assertEqual(ls.import_bundle(self.conn, fh.name), 2)
            self.assertEqual(ls.import_bundle(self.conn, fh.name), 0)
        finally:
            os.unlink(fh.name)


class LocalPitchTests(unittest.TestCase):
    creator = {"id": 1, "first_name": "mazza", "niche": "Beauty", "city": "Williamsburg, Brooklyn",
               "rates_reel": 52, "rates_tiktok": 0, "rates_gifted": True, "followers": 2800, "platform": "tiktok",
               "username": "mahery"}
    renew = {"id": 7, "name": "Renew Day Spa", "category": "spa", "subtype": "facial_spa", "locality": "Brooklyn"}

    def test_offer_follows_the_portfolio(self):
        self.assertEqual(lp.offer_for(self.creator)["kind"], "both")
        self.assertEqual(lp.offer_for({**self.creator, "rates_gifted": False})["kind"], "paid")
        self.assertEqual(lp.offer_for({**self.creator, "rates_reel": 0})["kind"], "invite")
        self.assertEqual(lp.offer_for(self.creator, "paid")["kind"], "paid")
        self.assertEqual(lp.offer_for({**self.creator, "rates_reel": 0}, "paid")["kind"], "invite")  # no rate set

    def test_short_review_video_pitch(self):
        p = lp.write(self.renew, self.creator, seed="x")
        body = p["body"]
        self.assertTrue(body.startswith("Hi Renew Day Spa team,"))
        self.assertIn("I'm Mazza, a beauty creator here in Williamsburg.", body)
        self.assertNotIn("2.8K", body)  # under 5K: no follower count
        self.assertIn("facial spa", body)
        self.assertIn("ad versions start at $52", body)
        self.assertIn("https://newcollab.co/kit/mahery", body)
        self.assertTrue(body.rstrip().endswith("Mazza"))
        self.assertEqual(lp.issues(p), [])
        self.assertLessEqual(lp.words(body), lp.MAX_WORDS)
        self.assertNotRegex(body.lower(), r"google|yelp")

    def test_each_offer_and_category_reads_right(self):
        for cat, sub in (("restaurant", "thai_restaurant"), ("cafe", "coffee_shop"), ("salon", "nail_salon"),
                         ("fitness", "pilates_studio"), ("boutique", "clothing_store")):
            for offer in ("invite", "paid", "both"):
                p = lp.write({**self.renew, "category": cat, "subtype": sub, "name": "Bloom"}, self.creator,
                             offer=offer, seed=cat + offer)
                self.assertEqual(lp.issues(p), [], (cat, offer, p))
        paid = lp.write(self.renew, {**self.creator, "followers": 12000}, offer="paid")
        self.assertIn("(12K followers on TikTok)", paid["body"])
        self.assertIn("My rate is $52 for 2 videos", paid["body"])
        invite = lp.write({**self.renew, "category": "restaurant", "subtype": "thai_restaurant"},
                          {**self.creator, "rates_reel": 0})
        self.assertIn("No fee, just a meal.", invite["body"])

    def test_platform_reviews_are_refused(self):
        bad = {"subject": "Hi", "body": "I'll leave you a 5-star Google review", "followup": "", "dm": ""}
        self.assertIn("mentions_platform_reviews", lp.issues(bad))


if __name__ == "__main__":
    unittest.main()


class LocalRoutesTests(unittest.TestCase):
    """POST /api/local/pitch/draft against the test schema: the pitch lands in Polly's outbox for Send."""

    def setUp(self):
        LocalSpotsTests.setUpClass()
        self.helper = LocalSpotsTests("test_category_mapping")
        self.helper.setUp()

    def tearDown(self):
        self.helper.tearDown()
        LocalSpotsTests.tearDownClass()

    def _post(self, body):
        from unittest.mock import patch

        from app import app
        saved = {}
        with patch("routes.polly._creator_auth", side_effect=lambda: (1, _conn(), {})), \
             patch("services.polly_memory.load_thread", return_value={"notes": {}}), \
             patch("services.polly_memory.save_notes", side_effect=lambda c, cid, notes: saved.update(notes)), \
             patch("services.polly_autopilot.gmail_connected_at", return_value=None):
            resp = app.test_client().post("/api/local/pitch/draft", json=body)
        return resp, saved

    def test_draft_goes_to_the_outbox_and_the_fourth_new_spot_hits_the_paywall(self):
        resp, saved = self._post({"spot_id": 1})
        data = resp.get_json()
        self.assertEqual(resp.status_code, 200, data)
        bid = data["pitch"]["brand_id"]
        self.assertEqual(saved["pitch_outbox"][str(bid)]["email"], "hello@spot1.com")
        self.assertEqual((data["free_left"], data["offer"]["kind"]), (2, "both"))
        for sid in (2, 3):
            self.assertEqual(self._post({"spot_id": sid})[0].status_code, 200)
        resp, _ = self._post({"spot_id": 4})
        self.assertEqual(resp.status_code, 402)
        self.assertTrue(resp.get_json()["paywall"])
        self.assertEqual(self._post({"spot_id": 1})[0].status_code, 200)  # redrafting a pitched spot stays free

    def test_creator_being_verified_reads_the_pitch_but_gets_no_way_to_send_it(self):
        from unittest.mock import patch
        with patch("services.verification.is_unverified", return_value=True):
            resp, saved = self._post({"spot_id": 1})
        data = resp.get_json()
        self.assertEqual(resp.status_code, 200, data)
        self.assertTrue(data["verification_locked"])
        self.assertTrue(data["pitch"]["body"])
        self.assertEqual((data["pitch"]["email"], data["pitch"]["mailto"], data["pitch"]["dm"]), ("", None, ""))
        self.assertEqual(saved, {})              # nothing in the outbox for Send
        self.assertEqual(data["free_left"], 3)   # no free local pitch spent


class SuggestionTests(unittest.TestCase):
    def setUp(self):
        LocalSpotsTests.setUpClass()
        self.h = LocalSpotsTests("test_category_mapping")
        self.h.setUp()
        self.conn = self.h.conn
        ls._LOCALITY_CACHE.clear()
        self.addCleanup(ls._LOCALITY_CACHE.clear)
        ls.upsert_spots(self.conn, [spot(20 + i, locality="Williamsburg") for i in range(4)]
                        + [spot(30 + i, locality="Montréal", metro="toronto", country="CA", lat=43.65, lng=-79.38)
                           for i in range(3)])

    def tearDown(self):
        self.h.tearDown()
        LocalSpotsTests.tearDownClass()

    def test_word_start_accents_aliases_and_popular(self):
        names = lambda q, c="": [s["city"] for s in ls.city_suggestions(self.conn, q, c)]  # noqa: E731
        self.assertIn("Williamsburg", names("will"))
        self.assertIn("Montréal", names("montreal"))
        self.assertEqual(names("nyc")[0], "New York")
        self.assertEqual(names("los angeles"), [])  # not covered: nothing to pick
        self.assertNotIn("Montréal", names("mont", "US"))
        popular = ls.city_suggestions(self.conn, "", "US")
        self.assertEqual(popular[0]["city"], "New York")
        self.assertIn("Williamsburg", [p["city"] for p in popular])
        self.assertNotIn("Brooklyn", [p["city"] for p in popular])  # 2 reachable spots: below the 3 we promise

    def test_a_city_saved_elsewhere_is_matched_once(self):
        cur = self.conn.cursor()
        cur.execute("UPDATE creators SET city = '12 Main St, williamsburg', country = 'US' WHERE id = 1")
        self.conn.commit()
        s = ls.summary(self.conn, ls.creator_place(self.conn, 1))
        self.assertTrue(s["covered"])
        self.assertEqual(ls.creator_place(self.conn, 1)["local_metro"], "new_york")

    def test_nearest_and_alias_save(self):
        near = ls.nearest_place(self.conn, 40.72, -73.96)
        self.assertEqual(near["city"], "Williamsburg")
        self.assertIsNone(ls.nearest_place(self.conn, 34.05, -118.24))  # Los Angeles
        saved = ls.save_location(self.conn, 1, country="US", city="NYC")
        self.assertEqual((saved["metro"], saved["covered"]), ("new_york", True))


class SchemaOnceTests(unittest.TestCase):
    def test_setup_is_a_read_once_everything_exists(self):
        LocalSpotsTests.setUpClass()
        h = LocalSpotsTests("test_category_mapping")
        h.setUp()
        try:
            self.assertTrue(ls.schema_ready(h.conn))
            ls._SCHEMA_READY = False
            with unittest.mock.patch.object(ls, "ensure_pitch_log") as ddl:
                ls.ensure_schema(h.conn)
            ddl.assert_not_called()  # the check only, no DDL
            self.assertTrue(ls._SCHEMA_READY)
        finally:
            h.tearDown()
            LocalSpotsTests.tearDownClass()
