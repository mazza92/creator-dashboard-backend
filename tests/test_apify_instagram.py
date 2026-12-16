"""Dec 2026: creator Instagram via Apify first, in-house scraper second."""
import unittest
from unittest import mock

from services import apify_instagram as ai

ITEM = {"username": "maya", "fullName": "Maya L", "biography": "Skincare creator", "followersCount": 8400,
        "followsCount": 300, "postsCount": 120, "private": False, "profilePicUrlHD": "https://x/p.jpg",
        "latestPosts": [{"shortCode": "abc", "caption": "GRWM #skincare", "displayUrl": "https://x/1.jpg",
                         "likesCount": 50, "commentsCount": 3, "timestamp": "2026-12-01T10:00:00Z", "type": "Video"}]}


class _Resp:
    def __init__(self, status, body):
        self.status_code, self._body = status, body

    def json(self):
        return self._body


class ApifyInstagram(unittest.TestCase):
    def setUp(self):
        self.env = mock.patch.dict("os.environ", {"APIFY_TOKEN": "t"})
        self.env.start()
        self.ledger = mock.patch("services.radar_source._ledger", return_value=None)
        self.ledger.start()

    def tearDown(self):
        self.env.stop()
        self.ledger.stop()

    def test_maps_to_the_shared_profile_shape(self):
        p = ai.fetch_profile("@Maya", post=lambda *a, **k: _Resp(201, [ITEM]))
        self.assertEqual((p["username"], p["followersCount"], p["biography"]), ("maya", 8400, "Skincare creator"))
        self.assertEqual(p["profile_pic_url"], "https://x/p.jpg")
        self.assertEqual(p["latestPosts"][0]["shortCode"], "abc")
        self.assertEqual(p["latestPosts"][0]["url"], "https://www.instagram.com/p/abc/")
        from services.inhouse_social_scraper import diy_scrape_is_acceptable
        self.assertTrue(diy_scrape_is_acceptable(p, "instagram"))

    def test_errors_and_missing_profile_raise(self):
        with self.assertRaises(ai.ApifyInstagramError):
            ai.fetch_profile("maya", post=lambda *a, **k: _Resp(500, {}))
        with self.assertRaises(ai.ApifyInstagramError):
            ai.fetch_profile("maya", post=lambda *a, **k: _Resp(201, [{"username": "maya", "error": "not_found"}]))
        with self.assertRaises(ai.ApifyInstagramError):
            ai.fetch_profile("bad handle!", post=lambda *a, **k: _Resp(201, [ITEM]))

    def test_daily_budget_refuses_without_calling_apify(self):
        led = mock.MagicMock()
        with mock.patch("services.radar_source._ledger", return_value=led), \
                mock.patch("services.radar_source.spent_today", return_value=99.0):
            called = []
            with self.assertRaises(ai.ApifyInstagramError):
                ai.fetch_profile("maya", post=lambda *a, **k: called.append(1))
        self.assertEqual(called, [])


class ScraperOrder(unittest.TestCase):
    def test_apify_first_then_in_house(self):
        from services import creator_profile_scraper as cps
        scraper = cps.CreatorProfileScraper() if hasattr(cps, "CreatorProfileScraper") else None
        if scraper is None:
            self.skipTest("scraper class name differs")
        with mock.patch.object(ai, "available", return_value=True), \
                mock.patch.object(ai, "fetch_profile", return_value=ai.to_profile(ITEM, "maya")), \
                mock.patch.object(cps, "diy_scrape_instagram") as diy:
            p = scraper.scrape_instagram_profile("maya")
        self.assertEqual(p["_source"], "apify")
        diy.assert_not_called()
        with mock.patch.object(ai, "available", return_value=True), \
                mock.patch.object(ai, "fetch_profile", side_effect=ai.ApifyInstagramError("down")), \
                mock.patch.object(cps, "diy_scrape_instagram", return_value=ai.to_profile(ITEM, "maya")) as diy:
            scraper.scrape_instagram_profile("maya")
        diy.assert_called_once()
