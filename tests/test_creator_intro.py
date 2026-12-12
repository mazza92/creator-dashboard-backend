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
               "country": "FR", "rates_reel": 180}

    def test_sections(self):
        takes = ci.build_script(self.PROFILE)["takes"]
        self.assertEqual([t["n"] for t in takes], [1, 2, 3])
        self.assertEqual([t["title"] for t in takes], ["Meet me", "Product example", "Let's create together"])
        self.assertEqual([t["caption"] for t in takes], [t["title"] for t in takes])
        self.assertEqual([t["camera"] for t in takes], ["user", "environment_ok", "user"])
        self.assertEqual(takes[0]["prompt"], "Tell brands your name, location and what you create.")
        self.assertEqual(takes[0]["say"], "Hey, I'm Emilie! I'm a beauty and lifestyle creator based in Paris. "
                                          "I love sharing products and experiences with my community.")
        self.assertEqual(takes[1]["say"], "Here's how I'd introduce a product to my audience.")
        self.assertTrue(takes[2]["say"].startswith("I love creating authentic, engaging content for brands."))
        self.assertEqual(takes[2]["tip"], "Back to selfie. Smile, you're done after this one.")
        for t in takes:
            self.assertTrue(t["prompt"] and t["tip"])
            self.assertNotIn("$", t["say"])  # rates are no longer part of the script

    def test_empty_profile_is_generic(self):
        takes = ci.build_script({})["takes"]
        self.assertEqual(takes[0]["say"], "Hey! I'm a content creator. "
                                          "I love sharing products and experiences with my community.")

    def test_country_when_no_city(self):
        say = ci.build_script({"first_name": "Sam Lee", "creator_niches": ["Fashion & Style"], "country": "GB",
                               "kit_theme": json.dumps({})})["takes"][0]["say"]
        self.assertTrue(say.startswith("Hey, I'm Sam! I'm a fashion creator based in the United Kingdom."))
        say = ci.build_script({"creator_niches": ["Outdoor"]})["takes"][0]["say"]
        self.assertTrue(say.startswith("Hey! I'm an outdoor creator."))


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
        with patch.object(kg, "ensure_kit", return_value="ana"), \
                patch.object(ci, "has_approved_intro", return_value=True):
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
    waitlist_joined_at timestamptz, created_at timestamptz DEFAULT NOW());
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
                         ["Meet me", "Product example", "Let's create together"])
        self.assertEqual(intro["status"], "pending_review")
        self.assertEqual(intro["captions_status"], "pending")
        self.assertIsNone(intro["takes"][0]["transcript"])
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

    def test_intro_is_optional_at_signup(self):
        self.assertFalse(ci.INTRO_REQUIRED_AT_SIGNUP)
        self.assertFalse(ci.intro_required_for(self.conn, 2))
        self.assertTrue(ci.intro_eligible('approved'))
        self.assertTrue(ci.intro_eligible('pro_approved'))
        self.assertFalse(ci.intro_eligible('pending'))
        self.assertFalse(ci.intro_eligible(None))

    @patch.object(ci, "INTRO_REQUIRED_AT_SIGNUP", True)
    def test_onboarding_gate(self):
        cur = self.conn.cursor()
        self.assertTrue(ci.intro_required_for(self.conn, 2))   # new signup, no intro
        # Signup marks creators 'pending' straight away: still required.
        cur.execute("UPDATE creators SET approval_status = 'pending' WHERE id = 8"); self.conn.commit()
        self.assertTrue(ci.intro_required_for(self.conn, 2))
        # Creators from before the launch, or already approved / rejected, are not affected.
        cur.execute("UPDATE creators SET created_at = '2026-11-01' WHERE id = 8"); self.conn.commit()
        self.assertFalse(ci.intro_required_for(self.conn, 2))
        cur.execute("UPDATE creators SET created_at = NOW(), approval_status = 'approved' WHERE id = 8")
        self.conn.commit()
        self.assertFalse(ci.intro_required_for(self.conn, 2))
        cur.execute("UPDATE creators SET approval_status = 'pending' WHERE id = 8"); self.conn.commit()
        self.assertFalse(ci.intro_required_for(self.conn, 99))
        ci.save_intro(self.conn, 8, _takes(cid=8), None)
        self.assertFalse(ci.intro_required_for(self.conn, 2))

    def test_intro_missing_sql(self):
        ci.ensure_tables(self.conn)
        cur = self.conn.cursor()
        cur.execute("UPDATE creators SET approval_status = 'pending', created_at = NOW()")
        self.conn.commit()
        q = f"SELECT c.id FROM creators c WHERE {ci.intro_missing_sql('c')} ORDER BY c.id"
        cur.execute(q)
        before = [r[0] for r in cur.fetchall()]
        self.assertIn(8, before)
        ci.save_intro(self.conn, 8, _takes(cid=8), None)
        cur.execute(q)
        self.assertNotIn(8, [r[0] for r in cur.fetchall()])

    def test_saving_the_intro_submits_a_pending_signup(self):
        cur = self.conn.cursor()
        cur.execute("""UPDATE creators SET creator_niches = ARRAY['skincare'], approval_status = 'pending',
                       waitlist_joined_at = NULL WHERE id = 8""")
        self.conn.commit()
        self.assertTrue(ci.save_intro(self.conn, 8, _takes(cid=8), None)["submitted_for_review"])
        cur.execute("SELECT waitlist_joined_at FROM creators WHERE id = 8")
        self.assertIsNotNone(cur.fetchone()[0])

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

    def _public(self, slug):
        from flask import Flask

        import portfolio_routes as pr
        app = Flask(__name__)
        app.register_blueprint(pr.portfolio_bp)
        ua = {"User-Agent": "Mozilla/5.0 (Macintosh) Chrome/120"}
        with patch.object(pr, "get_db_connection", side_effect=_conn), \
                patch.object(pr, "_KIT_LAYOUT_READY", True), patch.object(pr, "_KIT_THEME_READY", True):
            return app.test_client().get(f"/api/portfolio/public/{slug}", headers=ua).get_json()

    def test_public_kit_payload_includes_only_an_approved_intro(self):
        ci.save_intro(self.conn, 7, _takes(), f"{PUB}/7/{BATCH}/thumb.jpg")
        self.assertIsNone(self._public("emilie")["intro"])  # pending review: not public yet
        with patch.object(ci, "notify_rejection", return_value=True):
            ci.review_intro(self.conn, 7, "approve", admin_id=1)
        data = self._public("emilie")
        other = self._public("bo")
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

    def test_review_flow(self):
        ci.save_intro(self.conn, 7, _takes(), None)
        self.assertEqual(ci.pending_reviews(self.conn)["total"], 1)
        with patch("services.polly_autopilot.post_thread_note", return_value=True) as note:
            intro = ci.review_intro(self.conn, 7, "reject", "Your face is in shadow", admin_id=1)
        self.assertEqual(intro["status"], "rejected")
        self.assertEqual(intro["review_note"], "Your face is in shadow")
        text = note.call_args.args[2]
        self.assertTrue(text.startswith("Your intro needs a new take: Your face is in shadow."))
        self.assertEqual(note.call_args.args[3][0]["href"], "/creator/dashboard/my-kit")
        self.assertEqual(ci.pending_reviews(self.conn)["total"], 0)
        self.assertEqual(ci.pending_reviews(self.conn, status="rejected")["intros"][0]["creator_id"], 7)
        self.assertFalse(ci.has_approved_intro(self.conn, 7))
        self.assertTrue(ci.has_intro(self.conn, 7))

        # Re-recording goes back to review; approving makes it public / pitch-ready.
        again = ci.save_intro(self.conn, 7, _takes(batch="ffffffff00000000"), None)
        self.assertEqual(again["status"], "pending_review")
        self.assertIsNone(again["review_note"])
        row = ci.pending_reviews(self.conn)["intros"][0]
        self.assertEqual((row["creator_id"], row["username"], row["approval_status"]), (7, "emilie", "pending"))
        self.assertEqual(ci.review_intro(self.conn, 7, "approve")["status"], "approved")
        self.assertTrue(ci.has_approved_intro(self.conn, 7))
        with self.assertRaises(ValueError):
            ci.review_intro(self.conn, 7, "maybe")
        self.assertIsNone(ci.review_intro(self.conn, 8, "approve"))

    def test_approving_a_creator_approves_a_pending_intro(self):
        ci.save_intro(self.conn, 7, _takes(), None)
        cur = self.conn.cursor(cursor_factory=RealDictCursor)
        self.assertTrue(ci.approve_pending_intro(cur, 7, 1))
        self.conn.commit()
        self.assertEqual(ci.get_intro(self.conn, 7)["status"], "approved")
        self.assertFalse(ci.approve_pending_intro(cur, 7, 1))  # nothing pending any more

    def test_review_routes(self):
        from flask import Flask

        import routes.admin_creators as ac
        ci.save_intro(self.conn, 7, _takes(), None)
        app = Flask(__name__)
        app.secret_key = "t"
        app.register_blueprint(ac.admin_creators_bp)
        # test_admin_creators_search imports the module with psycopg2 stubbed: give it the real cursor class.
        with patch.object(ac, "get_db_connection", side_effect=_conn), patch.object(ac, "RealDictCursor", RealDictCursor), \
                patch("services.admin_auth.session_user_is_admin", return_value=True), \
                patch.object(ac, "session_user_is_admin", return_value=True), \
                patch.object(ac, "admin_token_valid", return_value=True), \
                patch.object(ac, "_admin_actor_id", return_value=1), \
                patch.object(ci, "notify_rejection", return_value=True):
            client = app.test_client()
            listed = client.get("/api/admin/creators/intro-reviews").get_json()
            self.assertEqual([r["creator_id"] for r in listed["intros"]], [7])
            bad = client.post("/api/admin/creators/7/intro/review", json={"decision": "nope"})
            self.assertEqual(bad.status_code, 400, bad.get_data(as_text=True))
            missing = client.post("/api/admin/creators/8/intro/review", json={"decision": "approve"})
            self.assertEqual(missing.status_code, 404)
            done = client.post("/api/admin/creators/7/intro/review",
                               json={"decision": "reject", "note": "Too dark"}).get_json()
        self.assertEqual((done["intro"]["status"], done["intro"]["review_note"]), ("rejected", "Too dark"))

    def test_captions_cron(self):
        ci.save_intro(self.conn, 7, _takes(), None)
        ci.save_intro(self.conn, 8, _takes(cid=8), None)
        calls = []

        def fake(url, mime):
            calls.append(url)
            if "/8/" in url and "take2" in url:
                raise RuntimeError("gemini 500")
            return f"said {url[-10:]}"

        out = ci.run_captions(self.conn, transcribe=fake)
        self.assertEqual(out["done"], 1)
        intro = ci.get_intro(self.conn, 7)
        self.assertEqual(intro["captions_status"], "done")
        self.assertTrue(all(t["transcript"].startswith("said ") for t in intro["takes"]))
        self.assertEqual(ci.get_intro(self.conn, 8)["captions_status"], "pending")  # take 2: 2 attempts so far
        out = ci.run_captions(self.conn, transcribe=fake)  # third attempt fails -> give up
        self.assertEqual(out["failed"], 1)
        failed = ci.get_intro(self.conn, 8)
        self.assertEqual(failed["captions_status"], "failed")
        self.assertIsNone(failed["takes"][1]["transcript"])
        self.assertEqual(failed["takes"][0]["transcript"][:5], "said ")
        n = len(calls)
        ci.run_captions(self.conn, transcribe=fake)
        self.assertEqual(len(calls), n)  # nothing pending

    def test_captions_skip_a_rerecorded_intro(self):
        ci.save_intro(self.conn, 7, _takes(), None)

        def rerecord_meanwhile(url, mime):
            c = _conn()
            c.cursor().execute("UPDATE creator_intros SET updated_at = NOW() + INTERVAL '1 second'")
            c.commit()
            c.close()
            return "old words"

        ci.run_captions(self.conn, transcribe=rerecord_meanwhile, max_takes=1)
        intro = ci.get_intro(self.conn, 7)
        self.assertEqual(intro["captions_status"], "pending")
        self.assertIsNone(intro["takes"][0]["transcript"])

    def test_transcribe_take_calls_gemini_inline(self):
        video = MagicMock(status_code=200, content=b"\x00" * 100)
        gem = MagicMock(status_code=200)
        gem.json.return_value = {"candidates": [{"content": {"parts": [{"text": ' "Hey, I\'m Emilie!" \n'}]}}]}
        with patch.dict(os.environ, {"GEMINI_API_KEY": "k", "GEMINI_CAPTION_MODEL": "m-1"}), \
                patch.object(ci.requests, "get", return_value=video), \
                patch.object(ci.requests, "post", return_value=gem) as post:
            text = ci.transcribe_take(f"{PUB}/7/{BATCH}/take1.webm", "video/webm")
        self.assertEqual(text, "Hey, I'm Emilie!")
        self.assertIn("/models/m-1:generateContent", post.call_args.args[0])
        part = post.call_args.kwargs["json"]["contents"][0]["parts"][0]["inline_data"]
        self.assertEqual(part["mime_type"], "video/webm")
        with patch.dict(os.environ, {"GEMINI_API_KEY": "k"}), \
                patch.object(ci.requests, "get", return_value=MagicMock(status_code=200, content=b"x" * (21 << 20))):
            with self.assertRaises(RuntimeError):
                ci.transcribe_take(f"{PUB}/7/{BATCH}/take1.webm", "video/webm")


if __name__ == "__main__":
    unittest.main()
