"""Instagram onboarding check is paused: any Instagram handle passes and is reviewed by hand."""
import unittest
from unittest.mock import MagicMock, patch

from services.inhouse_social_scraper import InHouseScrapeError
from services.profile_quality import resolve_verified_onboarding_followers
from tests.test_creator_country import _cookie_sessions


class ResolveTests(unittest.TestCase):
    def test_manual_review_handle_passes_with_zero_followers(self):
        q = {"handle": "jilliane.smith", "platform": "instagram", "followers": 0, "manual_review": True}
        self.assertEqual(resolve_verified_onboarding_followers(
            username="jilliane.smith", platform="instagram", quality_session=q), 0)

    def test_manual_review_is_tied_to_the_handle(self):
        q = {"handle": "jilliane.smith", "platform": "instagram", "followers": 0, "manual_review": True}
        with self.assertRaises(ValueError):
            resolve_verified_onboarding_followers(username="someone.else", platform="instagram", quality_session=q)


class ScrapeEndpointTests(unittest.TestCase):
    def setUp(self):
        import app as app_module
        self.m = app_module
        self._si = app_module.app.session_interface
        app_module.app.session_interface = _cookie_sessions()
        self.client = app_module.app.test_client()
        with self.client.session_transaction() as s:
            s["user_id"] = 901
            s["user_role"] = "creator"

    def tearDown(self):
        self.m.app.session_interface = self._si

    def _post(self, platform, side_effect):
        with patch.object(self.m, "_email_code_pending", return_value=False), \
             patch.object(self.m, "get_db_connection", return_value=MagicMock()), \
             patch("services.creator_profile_scraper.scrape_and_enrich_creator", side_effect=side_effect):
            return self.client.post("/api/user/onboarding/scrape", json={"handle": "@Jilliane.Smith", "platform": platform})

    def test_instagram_scrape_failure_passes_for_manual_review(self):
        r = self._post("instagram", InHouseScrapeError("Incomplete Instagram profile (missing latest_post)"))
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        self.assertTrue(body["success"] and body["manual_review"])
        with self.client.session_transaction() as s:
            self.assertEqual(s["onboarding_quality"],
                             {"handle": "jilliane.smith", "platform": "instagram", "followers": 0, "manual_review": True})

    def test_tiktok_failure_still_blocks(self):
        r = self._post("tiktok", ValueError("Account @x is private"))
        self.assertEqual(r.status_code, 400)
        with self.client.session_transaction() as s:
            self.assertNotIn("onboarding_quality", s)


if __name__ == "__main__":
    unittest.main()
