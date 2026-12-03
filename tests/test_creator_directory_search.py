import json
import unittest

from services.creator_directory_search import (
    build_response,
    clean_country,
    clean_limit,
    clean_platform,
    follower_band,
    niche_score,
    rate_limited,
    search_creators,
    serialize,
)


def _row(cid, niches, kit=None, platform="tiktok", country="US", er=0.042, followers=4200, pro=False):
    return {
        "id": cid,
        "username": f"user{cid}",
        "social_platform": platform,
        "niche": json.dumps(niches),
        "creator_niches": [],
        "kit_slug": kit or f"user{cid}",
        "kit_niches": None,
        "kit_published": bool(kit),
        "followers": followers,
        "engagement": er,
        "total_views": 49000,
        "total_posts": 2,
        "country_raw": country,
        "gifted_collabs": 3,
        "is_pro": pro,
    }


class TestCleaning(unittest.TestCase):
    def test_limits_and_platform(self):
        self.assertEqual(clean_limit(None), 5)
        self.assertEqual(clean_limit(99), 8)
        self.assertEqual(clean_limit(0), 1)
        self.assertEqual(clean_limit(99, 24), 24)
        self.assertEqual(clean_platform("Instagram"), "instagram")
        self.assertEqual(clean_platform("snapchat"), "tiktok")

    def test_country(self):
        self.assertEqual(clean_country("uk"), "GB")
        self.assertEqual(clean_country("fr"), "FR")
        self.assertIsNone(clean_country(""))

    def test_follower_band(self):
        self.assertEqual(follower_band(4200), "1K-5K")
        self.assertEqual(follower_band(0), "Under 1K")
        self.assertEqual(follower_band(250000), "100K+")


class TestNiche(unittest.TestCase):
    def test_direct_beats_lane(self):
        self.assertEqual(niche_score("skincare", ["skincare", "fashion"]), 2)
        self.assertEqual(niche_score("skincare", ["makeup"]), 1)
        self.assertEqual(niche_score("skincare", ["gaming"]), 0)

    def test_word_level_matches(self):
        self.assertEqual(niche_score("pet products", ["pet"]), 2)
        self.assertEqual(niche_score("skin care", ["skincare"]), 2)
        self.assertEqual(niche_score("supplements", ["food & nutrition", "supplement"]), 2)
        self.assertEqual(niche_score("tech accessories", ["gaming"]), 0)


class TestSerialize(unittest.TestCase):
    def test_public_kit_gets_handle_and_utm(self):
        card = serialize(_row(1, ["skincare"], kit="sarah_skinfix"), "skincare")
        self.assertEqual(card["handle"], "@sarah_skinfix")
        self.assertIn("/kit/sarah_skinfix?utm_source=chatgpt&utm_medium=plugin", card["preview_url"])
        self.assertEqual(card["engagement_rate"], "4.2%")
        self.assertEqual(card["avg_views"], "24,500")

    def test_private_creator_is_anonymous(self):
        card = serialize(_row(2, ["skincare"]), "skincare")
        self.assertIsNone(card["handle"])
        self.assertNotIn("preview_url", card)
        blob = json.dumps(card)
        for leak in ("user2", "@", "email", "phone", "address"):
            self.assertNotIn(leak, blob)

    def test_media_only_for_public_kits_on_landing(self):
        public = _row(1, ["skincare"], kit="sarah")
        public["thumbnails"] = ["https://x.supabase.co/a.jpg", "http://insecure.jpg"]
        public["worked_with"] = ["Glow Co", "glow co", "Rhode"]
        private = _row(2, ["skincare"])
        private["thumbnails"] = ["https://x.supabase.co/b.jpg"]
        self.assertNotIn("thumbnails", serialize(public, "skincare"))
        card = serialize(public, "skincare", media=True)
        self.assertEqual(card["thumbnails"], ["https://x.supabase.co/a.jpg"])
        self.assertEqual(card["worked_with"], ["Glow Co", "Rhode"])
        self.assertNotIn("thumbnails", serialize(private, "skincare", media=True))

    def test_primary_niche_ranks_first(self):
        side = _row(1, ["beauty", "pet"], kit="side", followers=90000)
        main = _row(2, ["pet", "lifestyle"], kit="main", followers=1900)
        out = build_response([side, main], "pet", "all", None, 5)
        self.assertEqual([c["handle"] for c in out["creators"]], ["@main", "@side"])

    def test_micro_reach_beats_nano_engagement(self):
        nano = _row(1, ["skincare"], kit="nano", followers=400, er=0.2)
        micro = _row(2, ["skincare"], kit="micro", followers=8000, er=0.03)
        out = build_response([nano, micro], "skincare", "all", None, 5)
        self.assertEqual(out["creators"][0]["handle"], "@micro")
        self.assertIn("preview_url", out["how_to_present"])

    def test_landing_pages_and_prefers_visuals(self):
        rows = [_row(i, ["skincare"], kit=f"k{i}", followers=5000) for i in range(1, 6)]
        rows[4]["thumbnails"] = ["https://x.supabase.co/t.jpg"]
        rows[3]["avatar_url"] = "https://x.supabase.co/a.jpg"
        first = build_response(rows, "skincare", "all", None, 2, media=True)
        self.assertEqual([c["handle"] for c in first["creators"]], ["@k5", "@k4"])
        self.assertEqual(first["creators"][1]["avatar_url"], "https://x.supabase.co/a.jpg")
        self.assertTrue(first["has_more"])
        last = build_response(rows, "skincare", "all", None, 2, media=True, offset=4)
        self.assertEqual(len(last["creators"]), 1)
        self.assertFalse(last["has_more"])
        self.assertNotIn("has_more", build_response(rows, "skincare", "all", None, 2))

    def test_zero_collabs_omitted_and_gifting_flag(self):
        row = _row(9, ["skincare"], kit="k9")
        row["gifted_collabs"] = 0
        card = serialize(row, "skincare")
        self.assertNotIn("gifted_collabs", card)
        self.assertTrue(card["open_to_gifting"])
        row["open_to_gifting"] = False
        self.assertIs(serialize(row, "skincare")["open_to_gifting"], False)
        open_row = _row(10, ["skincare"], kit="k10")
        out = build_response([row, open_row], "skincare", "all", None, 5)
        self.assertEqual(out["creators"][0]["handle"], "@k10")

    def test_platform_falls_back_to_posts(self):
        row = _row(3, ["skincare"], platform=None)
        row["post_platform"] = "instagram"
        self.assertEqual(serialize(row, "skincare")["platform"], "Instagram")


class TestResponse(unittest.TestCase):
    def test_rank_filters_and_cta(self):
        rows = [
            _row(1, ["makeup"], kit="lanefit"),
            _row(2, ["skincare"]),
            _row(3, ["skincare"], kit="direct_kit"),
            _row(4, ["skincare"], platform="instagram"),
            _row(5, ["skincare"], country="FR"),
            _row(6, ["gaming"], kit="nope"),
        ]
        out = build_response(rows, "skincare", "tiktok", "US", 5)
        self.assertEqual(out["total_creators_found"], 3)
        self.assertEqual(out["creators"][0]["handle"], "@direct_kit")
        url = out["brand_cta"]["url"]
        self.assertIn("/brands/launch?niche=skincare", url)
        self.assertIn("utm_source=chatgpt", url)
        self.assertIn("utm_medium=plugin", url)
        self.assertIn("country=US", url)

    def test_missing_niche_raises(self):
        with self.assertRaises(ValueError):
            search_creators({"niche": "  "})


class TestWellKnown(unittest.TestCase):
    def test_challenge_token(self):
        import os
        from unittest import mock

        from flask import Flask

        from routes.integrations import wellknown_bp

        app = Flask(__name__)
        app.register_blueprint(wellknown_bp)
        client = app.test_client()
        with mock.patch.dict(os.environ, {"OPENAI_APPS_CHALLENGE": ""}):
            self.assertEqual(client.get("/.well-known/openai-apps-challenge").status_code, 404)
        with mock.patch.dict(os.environ, {"OPENAI_APPS_CHALLENGE": " tok123 "}):
            resp = client.get("/.well-known/openai-apps-challenge")
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.get_data(as_text=True), "tok123")


class _FakeRedis:
    def __init__(self):
        self.store = {}

    def incr(self, key):
        self.store[key] = self.store.get(key, 0) + 1
        return self.store[key]

    def expire(self, key, ttl):
        return True


class TestRateLimit(unittest.TestCase):
    def test_blocks_after_limit_and_fails_open(self):
        r = _FakeRedis()
        hits = [rate_limited(r, "1.2.3.4", limit=2) for _ in range(3)]
        self.assertEqual(hits, [False, False, True])
        self.assertFalse(rate_limited(None, "1.2.3.4"))


class TestMcp(unittest.TestCase):
    def setUp(self):
        try:
            from routes import integrations
        except Exception as exc:
            self.skipTest(f"flask unavailable: {exc}")
        self.mod = integrations
        self.gpt = integrations.VARIANTS["chatgpt"]
        self.claude = integrations.VARIANTS["claude"]

    def test_initialize_and_list(self):
        init = self.mod._handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                     "params": {"protocolVersion": "2025-03-26"}}, self.gpt)
        self.assertEqual(init["result"]["protocolVersion"], "2025-03-26")
        self.assertIn("tools", init["result"]["capabilities"])
        tools = self.mod._handle_rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, self.gpt)
        tool = tools["result"]["tools"][0]
        self.assertEqual(tool["name"], "search_ugc_creators")
        self.assertEqual(tool["inputSchema"]["required"], ["niche"])
        self.assertTrue(tool["annotations"]["readOnlyHint"])

    def test_notification_has_no_reply(self):
        self.assertIsNone(self.mod._handle_rpc({"jsonrpc": "2.0", "method": "notifications/initialized"}, self.gpt))

    def test_unknown_method(self):
        out = self.mod._handle_rpc({"jsonrpc": "2.0", "id": 3, "method": "nope"}, self.gpt)
        self.assertEqual(out["error"]["code"], -32601)

    def test_claude_variant_has_no_behaviour_instructions(self):
        from unittest import mock

        init = self.mod._handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize"}, self.claude)
        self.assertNotIn("instructions", init["result"])
        tool = self.mod._handle_rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, self.claude)["result"]["tools"][0]
        self.assertEqual(tool["annotations"]["title"], "Search vetted UGC creators")
        self.assertNotIn("link every", tool["description"])
        payload = {"creators": [{"handle": "@a", "preview_url": "https://newcollab.co/kit/a?utm_source=chatgpt"}],
                   "brand_cta": {"url": "https://app.newcollab.co/brands/launch?utm_source=chatgpt"},
                   "how_to_present": "Show each handle"}
        with mock.patch.object(self.mod, "search_creators", return_value=payload), \
                mock.patch.object(self.mod, "_too_many", return_value=False), \
                mock.patch.object(self.mod, "_redis", return_value=None):
            out = self.mod._handle_rpc({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                        "params": {"name": "search_ugc_creators",
                                                   "arguments": {"niche": "skincare"}}}, self.claude)
        result = out["result"]["structuredContent"]
        self.assertNotIn("how_to_present", result)
        self.assertIn("utm_source=claude", result["brand_cta"]["url"])
        self.assertIn("utm_source=claude", result["creators"][0]["preview_url"])
        self.assertIn("utm_source=chatgpt", payload["brand_cta"]["url"])

    def test_gemini_variant_keeps_presentation_and_retags_links(self):
        from unittest import mock

        gemini = self.mod.VARIANTS["gemini"]
        init = self.mod._handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize"}, gemini)
        self.assertIn("instructions", init["result"])
        payload = {"creators": [{"handle": "@a", "preview_url": "https://newcollab.co/kit/a?utm_source=chatgpt"}],
                   "brand_cta": {"url": "https://app.newcollab.co/brands/launch?utm_source=chatgpt"},
                   "how_to_present": "Show each handle"}
        with mock.patch.object(self.mod, "search_creators", return_value=payload), \
                mock.patch.object(self.mod, "_too_many", return_value=False), \
                mock.patch.object(self.mod, "_redis", return_value=None):
            out = self.mod._handle_rpc({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                        "params": {"name": "search_ugc_creators",
                                                   "arguments": {"niche": "fitness"}}}, gemini)
        result = out["result"]["structuredContent"]
        self.assertIn("how_to_present", result)
        self.assertIn("utm_source=gemini", result["brand_cta"]["url"])
        self.assertIn("utm_source=gemini", result["creators"][0]["preview_url"])


if __name__ == "__main__":
    unittest.main()


class ConnectorPhotos(unittest.TestCase):
    """Dec 2026: ChatGPT showed made-up faces next to our creators because the connector sent no photo."""

    def test_connector_sends_real_photos_without_reordering_or_paging(self):
        from services.creator_directory_search import PHOTO_RULE

        rows = [_row(i, ["skincare"], kit=f"k{i}", followers=5000) for i in range(1, 4)]
        rows[2]["avatar_url"] = "https://x.supabase.co/me.jpg"
        rows[2]["thumbnails"] = ["https://x.supabase.co/t.jpg"]
        plain = build_response(rows, "skincare", "all", None, 3)
        withphotos = build_response(rows, "skincare", "all", None, 3, media=True, visual_first=False)
        self.assertEqual([c["handle"] for c in plain["creators"]], [c["handle"] for c in withphotos["creators"]])
        card = next(c for c in withphotos["creators"] if c["handle"] == "@k3")
        self.assertEqual(card["avatar_url"], "https://x.supabase.co/me.jpg")
        self.assertEqual(card["thumbnails"], ["https://x.supabase.co/t.jpg"])
        self.assertNotIn("has_more", withphotos)
        self.assertIn(PHOTO_RULE, withphotos["how_to_present"])
        self.assertNotIn("avatar_url", next(c for c in plain["creators"] if c["handle"] == "@k3"))

    def test_private_creators_never_get_a_photo(self):
        row = _row(1, ["skincare"])
        row["avatar_url"] = "https://x.supabase.co/private.jpg"
        self.assertNotIn("avatar_url", serialize(row, "skincare", media=True))


class ConnectorTools(unittest.TestCase):
    def test_chatgpt_and_claude_descriptions(self):
        from routes.integrations import CLAUDE_TOOL, INSTRUCTIONS, SEARCH_TOOL, VARIANTS
        self.assertIn("Never generate, search for or substitute a photo", SEARCH_TOOL["description"])
        self.assertIn("never generate or search for photos", INSTRUCTIONS)
        self.assertIn("profile photo URL", CLAUDE_TOOL["description"])
        self.assertNotIn("Never generate", CLAUDE_TOOL["description"])  # Claude's directory wants factual text
        self.assertNotIn("how_to_present", VARIANTS["claude"]["shape"]({"how_to_present": "x", "creators": []}))
