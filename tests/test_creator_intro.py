"""Creator intro video: script, storage URL rules, save/replace/delete, public kit, admin queue, pitches, gate."""

import json
import os
import unittest
from unittest.mock import MagicMock, patch

import psycopg2
from psycopg2.extras import RealDictCursor

from services import creator_intro as ci
from services import kit_guard as kg

BASE = "https://x.supabase.co"
PUB = f"{BASE}/storage/v1/object/public/creator-intros"
BATCH = "a1b2c3d4e5f60718"


def _takes(cid=7, batch=BATCH, ext="webm", durations=(9400, 8000, 10000)):
    return [{"n": n, "video_url": f"{PUB}/{cid}/{batch}/take{n}.{ext}",
             "poster_url": f"{PUB}/{cid}/{batch}/take{n}.jpg", "mime": f"video/{ext}",
             "duration_ms": durations[n - 1]} for n in (1, 2, 3)]


class Env(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"SUPABASE_URL": BASE, "SUPABASE_KEY": "sb_secret_t"})
        env.start()
        self.addCleanup(env.stop)
        ci._BUCKET_READY = False


class Script(unittest.TestCase):
    PROFILE = {"first_name": "emilie", "niche": '["Beauty & Skincare", "Lifestyle"]', "city": "Paris",
               "country": "FR", "rates_reel": 180, "rates_tiktok": 150, "rates_photo": 0,
               "kit_theme": {"services": [{"title": "Unboxings"}, {"title": "Tutorials"}, {"title": "Hauls"}]}}

    def test_full_profile(self):
        takes = ci.build_script(self.PROFILE)["takes"]
        self.assertEqual([t["n"] for t in takes], [1, 2, 3])
        self.assertEqual([t["title"] for t in takes], ["Say hi", "Show a product", "Your offer"])
        self.assertEqual(takes[0]["say"], "Hi, I'm Emilie, a skincare UGC creator in Paris.")
        self.assertEqual(takes[0]["caption"], "Hi, I'm Emilie 👋")
        self.assertIn("texture up close", takes[1]["say"])
        self.assertIn("I film unboxings and how-to videos, from $150.", takes[2]["say"])
        self.assertIn("send me a brief", takes[2]["say"])
        self.assertEqual(takes[2]["caption"], "From $150 · send a brief")
        for t in takes:
            self.assertLessEqual(len(t["say"].split()), ci.MAX_SAY_WORDS)
            self.assertLessEqual(len(t["caption"]), ci.MAX_CAPTION)
            self.assertTrue(t["tip"])

    def test_empty_profile_falls_back(self):
        takes = ci.build_script({})["takes"]
        self.assertEqual(takes[0]["say"], "Hi, I'm a UGC creator.")
        self.assertIn("Rates and examples are below, send me a brief.", takes[2]["say"])
        self.assertEqual(takes[2]["caption"], "Send me a brief")
        self.assertNotIn("$", takes[2]["say"])

    def test_country_when_no_city_and_other_niche(self):
        takes = ci.build_script({"first_name": "Sam Lee", "creator_niches": ["Fashion & Style"], "country": "GB",
                                 "kit_theme": json.dumps({"services": [{"title": "OOTD / try-on"}]})})["takes"]
        self.assertEqual(takes[0]["say"], "Hi, I'm Sam, a fashion UGC creator in the United Kingdom.")
        self.assertIn("fit and movement", takes[1]["say"])
        self.assertTrue(takes[2]["say"].startswith("I film try-ons."))


class Urls(Env):
    def test_own_url_accepted(self):
        self.assertEqual(ci.path_from_url(f"{PUB}/7/{BATCH}/take1.webm", 7), f"7/{BATCH}/take1.webm")
        self.assertEqual(ci.path_from_url(f"{PUB}/7/{BATCH}/thumb.jpg", 7), f"7/{BATCH}/thumb.jpg")

    def test_rejects_other_bucket_creator_and_shapes(self):
        bad = [
            f"{BASE}/storage/v1/object/public/creators/7/{BATCH}/take1.webm",  # other bucket
            f"{PUB}/8/{BATCH}/take1.webm",                                      # other creator's prefix
            f"{PUB}/77/{BATCH}/take1.webm",
            f"https://evil.co/storage/v1/object/public/creator-intros/7/{BATCH}/take1.webm",
            f"{PUB}/7/{BATCH}/take1.webm?x=1",
            f"{PUB}/7/{BATCH}/take1.mov",                                       # camera-roll format
            f"{PUB}/7/../8/take1.webm",
            f"{PUB}/7/{BATCH}/evil.html",
            None, 42,
        ]
        for url in bad:
            self.assertIsNone(ci.path_from_url(url, 7), url)

    def test_object_paths_and_mimes(self):
        self.assertEqual(ci.object_path(7, BATCH, "take2", "video/mp4"), f"7/{BATCH}/take2.mp4")
        self.assertEqual(ci.object_path(7, BATCH, "poster3", "image/jpeg"), f"7/{BATCH}/take3.jpg")
        self.assertEqual(ci.object_path(7, BATCH, "thumb", "image/jpeg"), f"7/{BATCH}/thumb.jpg")
        for slot, mime, batch in [("take1", "video/quicktime", BATCH), ("take1", "image/jpeg", BATCH),
                                  ("poster1", "video/mp4", BATCH), ("take4", "video/mp4", BATCH),
                                  ("take1", "video/mp4", "../x")]:
            with self.assertRaises(ValueError):
                ci.object_path(7, batch, slot, mime)
        self.assertNotIn("video/quicktime", ci.ALLOWED_MIMES)

    def test_signed_upload_creates_bucket_and_returns_full_url(self):
        def post(url, **kw):
            resp = MagicMock(status_code=200, text="{}", content=b"{}")
            if url.endswith("/storage/v1/bucket"):
                resp.status_code, resp.text = 400, '{"error":"Duplicate","message":"The resource already exists"}'
            else:
                resp.json.return_value = {"url": f"/object/upload/sign/creator-intros/7/{BATCH}/take1.webm?token=abc"}
            return resp

        with patch.object(ci.requests, "post", side_effect=post) as p:
            out = ci.signed_upload(7, "take1", "video/webm", batch=BATCH)
        self.assertEqual(out["upload_url"],
                         f"{BASE}/storage/v1/object/upload/sign/creator-intros/7/{BATCH}/take1.webm?token=abc")
        self.assertEqual(out["public_url"], f"{PUB}/7/{BATCH}/take1.webm")
        self.assertEqual(out["batch"], BATCH)
        bucket_call = p.call_args_list[0]
        self.assertEqual(bucket_call.kwargs["json"]["id"], "creator-intros")
        self.assertTrue(bucket_call.kwargs["json"]["public"])
        self.assertEqual(bucket_call.kwargs["json"]["file_size_limit"], 25 * 1024 * 1024)
        self.assertEqual(sorted(bucket_call.kwargs["json"]["allowed_mime_types"]),
                         ["image/jpeg", "video/mp4", "video/webm"])
        self.assertTrue(ci._BUCKET_READY)

    def test_signed_upload_new_batch(self):
        resp = MagicMock(status_code=200, content=b"{}")
        resp.json.return_value = {"url": "/object/upload/sign/creator-intros/x?token=t"}
        with patch.object(ci.requests, "post", return_value=resp):
            out = ci.signed_upload(7, "thumb", "image/jpeg")
        self.assertRegex(out["batch"], r"^[0-9a-f]{16}$")
        self.assertTrue(out["public_url"].endswith(f"/7/{out['batch']}/thumb.jpg"))


class Validate(Env):
    def test_requires_three_takes(self):
        with self.assertRaises(ValueError):
            ci.validate_takes(7, _takes()[:2], None)
        with self.assertRaises(ValueError):
            ci.validate_takes(7, None, None)
        dup = _takes()
        dup[2]["n"] = 1
        with self.assertRaises(ValueError):
            ci.validate_takes(7, dup, None)

    def test_rejects_other_creator_and_long_takes(self):
        with self.assertRaises(ValueError):
            ci.validate_takes(7, _takes(cid=8), None)
        with self.assertRaises(ValueError):
            ci.validate_takes(7, _takes(durations=(9000, 11500, 9000)), None)
        missing = _takes()
        missing[0].pop("duration_ms")
        with self.assertRaises(ValueError):
            ci.validate_takes(7, missing, None)
        with self.assertRaises(ValueError):
            ci.validate_takes(7, _takes(), f"{PUB}/8/{BATCH}/thumb.jpg")
        swapped = _takes()
        swapped[0]["video_url"], swapped[1]["video_url"] = swapped[1]["video_url"], swapped[0]["video_url"]
        with self.assertRaises(ValueError):
            ci.validate_takes(7, swapped, None)
        qt = _takes()
        qt[0]["mime"] = "video/quicktime"
        with self.assertRaises(ValueError):
            ci.validate_takes(7, qt, None)

    def test_ok(self):
        out = ci.validate_takes(7, list(reversed(_takes())), f"{PUB}/7/{BATCH}/thumb.jpg")
        self.assertEqual([t["n"] for t in out], [1, 2, 3])
        self.assertEqual(out[0]["duration_ms"], 9400)


class KitLine(unittest.TestCase):
    URL = "https://newcollab.co/kit/ana"

    def test_intro_line(self):
        out = kg.add_kit_link("Hi team\n\nThanks,\nAna", self.URL, has_intro=True)
        self.assertIn(f"My 30-second intro and media kit: {self.URL}\n\nThanks,\nAna", out)
        self.assertNotIn("My media kit", out)

    def test_default_line_unchanged(self):
        self.assertIn("My media kit (rates, stats and recent videos)", kg.add_kit_link("Hi", self.URL))

    def test_with_kit_uses_intro(self):
        with patch.object(kg, "ensure_kit", return_value="ana"), patch.object(ci, "has_intro", return_value=True):
            out = kg.with_kit(object(), 7, "Hi team\n\nBest,\nAna")
        self.assertIn("My 30-second intro and media kit: https://newcollab.co/kit/ana", out)

    def test_has_intro_never_raises(self):
        self.assertFalse(ci.has_intro(object(), 7))


SCHEMA = "creator_intro_t"
DDL = f"""
DROP SCHEMA IF EXISTS {SCHEMA} CASCADE;
CREATE SCHEMA {SCHEMA};
SET search_path TO {SCHEMA};
CREATE TABLE users (id int PRIMARY KEY, first_name text, last_name text, country text, email text);
CREATE TABLE creators (id int PRIMARY KEY, user_id int, username text, kit_slug text, image_profile text,
    kit_tagline text, bio text, niche text, creator_niches text[], followers_count int, social_follower_count int,
    engagement_rate numeric, kit_published boolean, rates_reel int, rates_tiktok int, rates_photo int,
    rates_gifted boolean, kit_layout text, kit_theme jsonb, regions text, primary_age_range text,
    subscription_tier text, social_links text, social_handle text, social_platform text, social_media_count int,
    total_likes int, social_oauth_videos jsonb, platforms text, city text, country text, approval_status text,
    waitlist_joined_at timestamptz);
"""


def _conn():
    return psycopg2.connect(host=os.getenv("DB_HOST"), port=os.getenv("DB_PORT"), dbname=os.getenv("DB_NAME"),
                            user=os.getenv("DB_USER"), password=os.getenv("DB_PASSWORD") or None,
                            options=f"-c search_path={SCHEMA}")


class Db(Env):
    @classmethod
    def setUpClass(cls):
        try:
            boot = _conn()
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
        super().setUp()
        ci._READY = False
        self.conn = _conn()
        self.addCleanup(self.conn.close)
        cur = self.conn.cursor()
        cur.execute("""DROP TABLE IF EXISTS creator_intros;
            TRUNCATE users, creators;
            INSERT INTO users (id, first_name, country) VALUES (1, 'Emilie', 'France'), (2, 'Bo', NULL);
            INSERT INTO creators (id, user_id, username, kit_slug, niche, rates_reel, kit_theme, city, country,
                                  approval_status, kit_published)
            VALUES (7, 1, 'emilie', 'emilie', '["Beauty & Skincare"]', 150,
                    '{"services": [{"title": "Unboxings"}]}', 'Paris', 'FR', 'pending', true),
                   (8, 2, 'bo', 'bo', NULL, 0, NULL, NULL, NULL, NULL, true);""")
        self.conn.commit()
        self.deleted = []
        p = patch.object(ci, "delete_objects", side_effect=lambda paths: self.deleted.append(set(paths)) or True)
        p.start()
        self.addCleanup(p.stop)

    def test_save_replace_delete(self):
        self.assertIsNone(ci.get_intro(self.conn, 7))
        intro = ci.save_intro(self.conn, 7, _takes(), f"{PUB}/7/{BATCH}/thumb.jpg")
        self.assertEqual([t["caption"] for t in intro["takes"]],
                         ["Hi, I'm Emilie 👋", "Textures, up close", "From $150 · send a brief"])
        self.assertEqual(intro["thumb_url"], f"{PUB}/7/{BATCH}/thumb.jpg")
        self.assertTrue(intro["updated_at"])
        self.assertEqual(ci.get_intro(self.conn, 7)["takes"][2]["duration_ms"], 10000)

        new_batch = "ffffffff00000000"
        ci.save_intro(self.conn, 7, _takes(batch=new_batch, ext="mp4"), None)
        self.assertIn(f"7/{BATCH}/take1.webm", self.deleted[-1])
        self.assertIn(f"7/{BATCH}/thumb.jpg", self.deleted[-1])
        self.assertFalse(any(new_batch in p for p in self.deleted[-1]))

        with patch.object(ci, "folder_paths", return_value=[]):
            self.assertTrue(ci.delete_intro(self.conn, 7))
        self.assertIn(f"7/{new_batch}/take3.mp4", self.deleted[-1])
        self.assertIsNone(ci.get_intro(self.conn, 7))

    def test_load_intro_without_table(self):
        cur = self.conn.cursor(cursor_factory=RealDictCursor)
        self.assertIsNone(ci.load_intro(cur, 7))
        self.assertEqual(ci.load_intros(cur, [7, 8]), {})

    def test_onboarding_gate(self):
        self.assertTrue(ci.intro_required_for(self.conn, 2))   # not yet submitted, no intro
        self.assertFalse(ci.intro_required_for(self.conn, 1))  # already pending review: unaffected
        self.assertFalse(ci.intro_required_for(self.conn, 99))
        ci.save_intro(self.conn, 8, _takes(cid=8), None)
        self.assertFalse(ci.intro_required_for(self.conn, 2))

    def test_saving_the_intro_submits_an_onboarded_creator_for_review(self):
        cur = self.conn.cursor()
        cur.execute("UPDATE creators SET creator_niches = ARRAY['skincare'], approval_status = NULL WHERE id = 8")
        self.conn.commit()
        out = ci.save_intro(self.conn, 8, _takes(cid=8), None)
        self.assertTrue(out["submitted_for_review"])
        cur.execute("SELECT approval_status, waitlist_joined_at IS NOT NULL FROM creators WHERE id = 8")
        self.assertEqual(cur.fetchone(), ("pending", True))
        # Saving again (a retake) never re-submits or changes an existing status.
        self.assertFalse(ci.save_intro(self.conn, 8, _takes(cid=8), None)["submitted_for_review"])

    def test_no_niches_yet_means_not_submitted(self):
        cur = self.conn.cursor()
        cur.execute("UPDATE creators SET creator_niches = NULL, approval_status = NULL WHERE id = 8")
        self.conn.commit()
        self.assertFalse(ci.save_intro(self.conn, 8, _takes(cid=8), None)["submitted_for_review"])

    def test_admin_queue_rows(self):
        from routes.admin_creators import _attach_intros
        ci.save_intro(self.conn, 7, _takes(), None)
        rows = _attach_intros(self.conn.cursor(cursor_factory=RealDictCursor),
                              [{"creator_id": 7}, {"creator_id": 8}])
        self.assertTrue(rows[0]["has_intro"])
        self.assertEqual(len(rows[0]["intro"]["takes"]), 3)
        self.assertFalse(rows[1]["has_intro"])
        self.assertIsNone(rows[1]["intro"])

    def test_public_kit_payload_includes_intro(self):
        from flask import Flask

        import portfolio_routes as pr
        ci.save_intro(self.conn, 7, _takes(), f"{PUB}/7/{BATCH}/thumb.jpg")
        app = Flask(__name__)
        app.register_blueprint(pr.portfolio_bp)
        ua = {"User-Agent": "Mozilla/5.0 (Macintosh) Chrome/120"}
        with patch.object(pr, "get_db_connection", side_effect=_conn), \
                patch.object(pr, "_KIT_LAYOUT_READY", True), patch.object(pr, "_KIT_THEME_READY", True):
            client = app.test_client()
            data = client.get("/api/portfolio/public/emilie", headers=ua).get_json()
            other = client.get("/api/portfolio/public/bo", headers=ua).get_json()
        self.assertEqual(data["creator_id"], 7)
        self.assertEqual(data["intro"]["thumb_url"], f"{PUB}/7/{BATCH}/thumb.jpg")
        self.assertEqual([t["n"] for t in data["intro"]["takes"]], [1, 2, 3])
        self.assertIn("intro", other)
        self.assertIsNone(other["intro"])

    def _client(self, creator_id=7):
        from flask import Flask

        from routes import creator_intro as routes
        app = Flask(__name__)
        app.register_blueprint(routes.creator_intro_bp)
        p = patch.object(routes, "_auth", side_effect=lambda: (creator_id, _conn()) if creator_id else (None, None))
        p.start()
        self.addCleanup(p.stop)
        return app.test_client()

    def test_routes(self):
        client = self._client()
        got = client.get("/api/creator/intro").get_json()
        self.assertTrue(got["success"])
        self.assertIsNone(got["intro"])
        self.assertEqual(len(got["script"]["takes"]), 3)

        resp = client.put("/api/creator/intro", json={"takes": _takes()[:2]})
        self.assertEqual(resp.status_code, 400)
        resp = client.post("/api/creator/intro/upload-url", json={"slot": "take1", "mime": "video/quicktime"})
        self.assertEqual(resp.status_code, 400)

        resp = client.put("/api/creator/intro", json={"takes": _takes(), "thumb_url": f"{PUB}/7/{BATCH}/thumb.jpg"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.get_json()["intro"]["takes"]), 3)
        self.assertIsNotNone(client.get("/api/creator/intro").get_json()["intro"])

        with patch.object(ci, "folder_paths", return_value=[]):
            self.assertTrue(client.delete("/api/creator/intro").get_json()["success"])
        self.assertIsNone(client.get("/api/creator/intro").get_json()["intro"])

    def test_routes_need_a_creator(self):
        self.assertEqual(self._client(None).get("/api/creator/intro").status_code, 401)


if __name__ == "__main__":
    unittest.main()
