import unittest
from unittest import mock

from services import brand_autopublish as ap

GOOD = {"id": 1, "brand_name": "Glow", "website": "https://glow.co", "contact_email": "hi@glow.co",
        "email_status": "unverified", "logo_url": None, "description": "",
        "category_checked_at": None}


class TestPublishReady(unittest.TestCase):
    def test_all_checks_needed(self):
        brand = {"logo_url": "https://img.logo.dev/glow.co", "description": "Clean skincare made for sensitive, reactive skin."}
        self.assertEqual(ap.publish_ready({"pass": True}, brand), [])
        self.assertIn("logo: missing", ap.publish_ready({"pass": True}, {**brand, "logo_url": None}))
        self.assertIn("logo: missing", ap.publish_ready(
            {"pass": True}, {**brand, "logo_url": "https://www.google.com/s2/favicons?domain=glow.co"}))
        self.assertIn("description: missing or too short", ap.publish_ready({"pass": True}, {**brand, "description": "Skincare"}))
        self.assertEqual(ap.publish_ready({"pass": False, "reasons": ["inbox: no contact email"]}, brand),
                         ["inbox: no contact email"])
        self.assertEqual(ap.publish_ready({"pass": True, "override": "rejected"}, brand), ["admin rejected"])


class TestRun(unittest.TestCase):
    def _run(self, gate, profile_updates=None, logo="https://img.logo.dev/glow.co", brand=None, found=None):
        conn = mock.MagicMock()
        brand = dict(brand or GOOD)
        published, tried = [], []
        updates = profile_updates if profile_updates is not None else {
            "description": "Clean skincare made for sensitive skin, loved by creators.", "category": "skincare"}
        with mock.patch("services.db_ddl.ensure_columns"), \
                mock.patch.object(ap, "_drafts", return_value=[brand]), \
                mock.patch("services.contact_repair.hunter_verify", return_value="valid") as verify, \
                mock.patch("services.contact_repair._save_status"), \
                mock.patch("services.contact_repair.find_replacement", return_value=found) as finder, \
                mock.patch("services.contact_repair._swap") as swap, \
                mock.patch("services.brand_image_scraper.scrape_brand_images", return_value={"logo_url": logo}), \
                mock.patch("services.brand_profile_ai.ensure_profile_columns"), \
                mock.patch("services.brand_profile_ai.enrich", return_value={"profile": {"x": 1}, "updates": updates}), \
                mock.patch("services.brand_profile_ai.write_updates"), \
                mock.patch("services.brand_quality_gate.evaluate", return_value=gate), \
                mock.patch.object(ap, "_publish", side_effect=lambda c, b: published.append(b)), \
                mock.patch.object(ap, "_tried", side_effect=lambda c, b: tried.append(b)):
            out = ap.run(conn)
        self.finder, self.swap = finder, swap
        return out, published, tried, verify

    def test_publishes_when_everything_passes(self):
        out, published, tried, verify = self._run({"pass": True})
        self.assertEqual(published, [1])
        self.assertEqual(tried, [])
        verify.assert_called_once()
        self.assertEqual((out["verified"], out["logos"], out["profiled"], out["published_count"]), (1, 1, 1, 1))

    def test_gate_fail_stays_draft(self):
        out, published, tried, _ = self._run({"pass": False, "reasons": ["inbox: email status invalid"]})
        self.assertEqual(published, [])
        self.assertEqual(tried, [1])
        self.assertEqual(out["waiting"], {"inbox": 1})

    def test_no_real_logo_stays_draft(self):
        out, published, _tried, _ = self._run({"pass": True}, logo="https://www.google.com/s2/favicons?domain=x")
        self.assertEqual(published, [])
        self.assertEqual(out["waiting"], {"logo": 1})

    def test_finds_an_inbox_when_the_scanner_had_none(self):
        out, published, _tried, verify = self._run(
            {"pass": True}, brand={**GOOD, "contact_email": None, "email_status": None},
            found={"email": "pr@glow.co", "status": "valid"})
        verify.assert_not_called()
        self.finder.assert_called_once()
        self.assertEqual(self.swap.call_args.args[3], "pr@glow.co")
        self.assertEqual((out["verified"], published), (1, [1]))


if __name__ == "__main__":
    unittest.main()


READY = {"id": 7, "brand_name": "Curated Co", "website": "https://curated.co", "contact_email": "creators@curated.co",
         "email_status": "valid", "email_bounce_count": 0, "logo_url": "https://img.logo.dev/curated.co",
         "description": "Clean haircare for curly hair, loved by creators across the UK.", "category": "haircare",
         "category_checked_at": "2026-11-01", "category_confidence": "high", "hero_product": "Curl cream",
         "source": "curated"}


class TestAtlasSources(unittest.TestCase):
    """Dec 2026 (Atlas Stage A): non-Meta drafts are judged by Atlas, in live or shadow mode per source."""

    def test_atlas_ready(self):
        self.assertEqual(ap.atlas_ready(READY), [])
        self.assertTrue(any(m.startswith("atlas") for m in ap.atlas_ready({**READY, "contact_email": "privacy@x.co"})))
        self.assertTrue(any(m.startswith("category") for m in ap.atlas_ready({**READY, "category_confidence": "low"})))
        self.assertIn("logo: missing", ap.atlas_ready({**READY, "logo_url": None}))
        dup = {"level": "hidden", "reasons": ["duplicate of brand 3"]}
        self.assertEqual(ap.atlas_ready(READY, dup), ["atlas: duplicate of brand 3"])

    def _run(self, env, brand=None):
        published, recorded = [], []
        with mock.patch.dict("os.environ", env, clear=False), \
                mock.patch("services.db_ddl.ensure_columns"), \
                mock.patch.object(ap, "_drafts", return_value=[]), \
                mock.patch.object(ap, "_other_drafts", return_value=[dict(brand or READY)]), \
                mock.patch.object(ap, "_stored_level", return_value=None), \
                mock.patch.object(ap, "_record", side_effect=lambda c, b, m, miss: recorded.append((m, miss))), \
                mock.patch.object(ap, "_publish", side_effect=lambda c, b: published.append(b)), \
                mock.patch.object(ap, "_tried"), \
                mock.patch.object(ap, "_find_logo", return_value=None), \
                mock.patch.object(ap, "_published_today", return_value=0), \
                mock.patch("services.contact_repair.hunter_verify") as verify:
            out = ap.run(mock.MagicMock())
        verify.assert_not_called()  # already verified: the cohort costs no Hunter credit
        return out, published, recorded

    def test_curated_is_live_by_default_and_can_go_back_to_shadow(self):
        """Dec 18 2026: curated, Awin and Shopify publish high-confidence drafts; ATLAS_AUTOPUBLISH_SHADOW undoes it."""
        import os
        os.environ.pop("ATLAS_AUTOPUBLISH_LIVE", None)
        _out, published, recorded = self._run({"ATLAS_AUTOPUBLISH_SHADOW": ""})
        self.assertEqual((published, recorded), ([7], [("live", [])]))
        out, published, recorded = self._run({"ATLAS_AUTOPUBLISH_SHADOW": "curated"})
        self.assertEqual((published, recorded), ([], [("shadow", [])]))
        self.assertEqual(out["shadow_would_publish"], 1)

    def test_daily_cap_stops_live_publishing(self):
        with mock.patch.object(ap, "MAX_LIVE_PER_DAY", 0):
            out, published, _rec = self._run({"ATLAS_AUTOPUBLISH_SHADOW": ""})
        self.assertEqual((published, out["daily_cap_reached"]), ([], True))

    def test_support_inbox_and_unverified_never_publish(self):
        _o, published, recorded = self._run({"ATLAS_AUTOPUBLISH_SHADOW": ""},
                                            brand={**READY, "contact_email": "complaints@curated.co"})
        self.assertEqual(published, [])
        self.assertTrue(recorded[0][1][0].startswith("inbox: customer support"))

    def test_precheck_and_inbox_rules(self):
        self.assertEqual(ap.precheck(READY), [])
        self.assertEqual(ap.precheck({**READY, "contact_email": "customercare@x.co"})[0][:24], "inbox: customer support ")
        self.assertEqual(ap.inbox_ready(READY), [])
        self.assertEqual(ap.inbox_ready({**READY, "email_status": "unverified"}), ["inbox: email status unverified"])
        self.assertTrue(ap.waiting_on_hunter(ap.inbox_ready({**READY, "email_status": "unverified"}), False))

    def test_shopify_market_and_size(self):
        shop = {**READY, "source": "shopify", "regions": ["US"], "web_rank": "52000"}
        self.assertEqual(ap.precheck(shop), [])
        self.assertEqual(ap.precheck({**shop, "regions": None}), ["shopify: market and size not checked yet"])
        self.assertEqual(ap.precheck({**shop, "regions": []}), ["shopify: outside target markets"])
        self.assertEqual(ap.precheck({**shop, "web_rank": "9000"}),
                         ["shopify: large retailer (rarely answers creators)"])
        self.assertEqual(ap.precheck({**shop, "web_rank": "0"}), [])  # not in the top 1M: small, fine

    def test_switch_to_live(self):
        out, published, recorded = self._run({"ATLAS_AUTOPUBLISH_LIVE": "curated", "ATLAS_AUTOPUBLISH_SHADOW": ""})
        self.assertEqual((published, recorded[0][0]), ([7], "live"))

    def test_not_ready_records_why(self):
        _out, published, recorded = self._run({}, brand={**READY, "logo_url": None})
        self.assertEqual(published, [])
        self.assertIn("logo: missing", recorded[0][1])


class TestMetaShare(unittest.TestCase):
    """Dec 3 2026: Meta drafts used the whole run (time and AI profiles), so curated drafts were never judged."""

    def _run(self, metas, others, seconds_per_meta=0.0):
        now = [0.0]
        recorded, profiled = [], []

        def profile(conn, brand):
            profiled.append(brand.get("source"))
            if brand.get("source") == ap.META:
                now[0] += seconds_per_meta
            return True

        with mock.patch.dict("os.environ", {"ATLAS_AUTOPUBLISH_LIVE": ""}, clear=False), \
                mock.patch("services.db_ddl.ensure_columns"), \
                mock.patch.object(ap, "_drafts", return_value=metas), \
                mock.patch.object(ap, "_other_drafts", return_value=others), \
                mock.patch.object(ap, "_verify_inbox", return_value=None), \
                mock.patch.object(ap, "_find_logo", return_value=None), \
                mock.patch.object(ap, "_profile", side_effect=profile), \
                mock.patch("services.brand_quality_gate.evaluate", return_value={"pass": False, "reasons": ["x"]}), \
                mock.patch.object(ap, "_stored_level", return_value=None), \
                mock.patch.object(ap, "_record", side_effect=lambda c, b, m, miss: recorded.append(b["id"])), \
                mock.patch.object(ap, "_publish"), \
                mock.patch.object(ap, "_tried"):
            out = ap.run(mock.MagicMock(), budget=120.0, profiles=25, clock=lambda: now[0])
        return out, recorded, profiled

    def test_slow_meta_drafts_leave_time_for_curated(self):
        metas = [{**GOOD, "id": 100 + i, "source": ap.META} for i in range(40)]
        out, recorded, _ = self._run(metas, [dict(READY)], seconds_per_meta=10.0)
        self.assertTrue(out["meta_stopped_early"])
        self.assertLess(out["drafts"], 40)
        self.assertEqual(recorded, [7])

    def test_meta_keeps_profiles_for_curated(self):
        metas = [{**GOOD, "id": 100 + i, "source": ap.META} for i in range(40)]
        needs_profile = {**READY, "category_checked_at": None}
        _out, recorded, profiled = self._run(metas, [needs_profile])
        self.assertEqual(profiled.count(ap.META), 13)
        self.assertIn("curated", profiled)
        self.assertEqual(recorded, [7])


class TestDailyUgcSources(unittest.TestCase):
    """Dec 3 2026: Meta brands no longer run out of tries while Hunter has no credits, and TikTok Radar brands get a
    contact found and verified each run so they can publish live."""

    def test_waiting_on_hunter(self):
        self.assertTrue(ap.waiting_on_hunter(["inbox: email status unverified"], hunter_ok=False))
        self.assertFalse(ap.waiting_on_hunter(["inbox: email status unverified"], hunter_ok=True))
        self.assertFalse(ap.waiting_on_hunter(["inbox: email status unverified", "logo: missing"], hunter_ok=False))
        self.assertFalse(ap.waiting_on_hunter([], hunter_ok=False))

    def _meta(self, missing, hunter_ok):
        tried = []
        with mock.patch("services.db_ddl.ensure_columns"), \
                mock.patch.object(ap, "_drafts", return_value=[dict(GOOD, source=ap.META,
                                                                    logo_url="https://img.logo.dev/glow.co",
                                                                    description="Clean skincare for sensitive skin, loved by creators.")]), \
                mock.patch.object(ap, "_other_drafts", return_value=[]), \
                mock.patch.object(ap, "_radar_drafts", return_value=[]), \
                mock.patch.object(ap, "_enrich"), \
                mock.patch("services.brand_quality_gate.evaluate", return_value={"pass": False, "reasons": missing}), \
                mock.patch.object(ap, "_hunter_ok", return_value=hunter_ok), \
                mock.patch.object(ap, "_publish"), \
                mock.patch.object(ap, "_tried", side_effect=lambda c, b: tried.append(b)):
            out = ap.run(mock.MagicMock())
        return out, tried

    def test_meta_keeps_its_tries_while_hunter_is_out(self):
        out, tried = self._meta(["inbox: email status unverified"], hunter_ok=False)
        self.assertEqual((tried, out["waiting_on_hunter"]), ([], 1))

    def test_meta_spends_a_try_for_a_real_problem(self):
        _out, tried = self._meta(["safety: cannabis"], hunter_ok=False)
        self.assertEqual(tried, [1])

    def test_radar_contact_is_saved_and_verified(self):
        conn = mock.MagicMock()
        radar = {**GOOD, "id": 40, "contact_email": None, "email_status": None, "website": None, "discovered_id": 7,
                 "source": ap.RADAR}
        verified = []

        def verify(c, brand):
            verified.append(brand["contact_email"])
            return "valid"

        with mock.patch("services.db_ddl.ensure_columns"), \
                mock.patch.object(ap, "_drafts", return_value=[]), \
                mock.patch.object(ap, "_other_drafts", return_value=[]), \
                mock.patch.object(ap, "_radar_drafts", return_value=[radar]), \
                mock.patch("services.radar_contact.find_contact",
                           return_value={"email": "Creators@Glow.co", "website": "https://glow.co"}) as find, \
                mock.patch.object(ap, "_verify_inbox", side_effect=verify):
            out = ap.run(conn)
        find.assert_called_once_with(conn, 7)
        self.assertEqual(verified, ["creators@glow.co"])
        self.assertEqual((out["radar_checked"], out["radar_contacts"], out["radar_verified"]), (1, 1, 1))
        sql = [c.args[0] for c in conn.cursor.return_value.execute.call_args_list]
        self.assertTrue(any("SET contact_email = %s, email_status = 'unverified'" in q for q in sql))

    def test_radar_is_live_by_default(self):
        import os
        os.environ.pop("ATLAS_AUTOPUBLISH_LIVE", None)
        self.assertEqual(ap.modes()[ap.RADAR], ap.LIVE)

    def test_publish_records_when(self):
        conn = mock.MagicMock()
        ap._publish(conn, 5)
        self.assertIn("published_at = NOW()", conn.cursor.return_value.execute.call_args.args[0])


class RadarCannotStopTheRun(unittest.TestCase):
    """Dec 4 2026: the Radar query failed ("id is ambiguous") and took curated/other sources down with it."""

    def test_radar_failure_still_judges_other_sources(self):
        recorded = []
        with mock.patch("services.db_ddl.ensure_columns"), \
                mock.patch.object(ap, "_drafts", return_value=[]), \
                mock.patch.object(ap, "_radar_drafts", side_effect=RuntimeError('column reference "id" is ambiguous')), \
                mock.patch.object(ap, "_other_drafts", return_value=[dict(READY)]), \
                mock.patch.object(ap, "_stored_level", return_value=None), \
                mock.patch.object(ap, "_record", side_effect=lambda c, b, m, miss: recorded.append(b["id"])), \
                mock.patch.object(ap, "_publish"), mock.patch.object(ap, "_tried"), \
                mock.patch("services.contact_repair.hunter_verify"):
            out = ap.run(mock.MagicMock())
        self.assertIn("ambiguous", out["radar_error"])
        self.assertEqual(recorded, [7])

    def test_radar_query_reads_draft_columns_in_a_subquery(self):
        conn = mock.MagicMock()
        ap._radar_drafts(conn, 5)
        sql = conn.cursor.return_value.execute.call_args.args[0]
        self.assertIn("SELECT x.*, db.id AS discovered_id", sql)
        self.assertIn(") x", sql)


class ExpiringLogos(unittest.TestCase):
    """Dec 16 2026: Facebook / Instagram image links expire, so they're replaced or cleared."""

    def test_expiring_cdn_link_is_not_a_logo(self):
        self.assertFalse(ap.has_logo("https://scontent-bru2-1.xx.fbcdn.net/v/t39/x.jpg"))
        self.assertFalse(ap.has_logo("https://scontent-cdg6-1.cdninstagram.com/v/t51/x.jpg"))
        self.assertTrue(ap.has_logo("https://brand.com/logo.png"))

    def test_repair_uses_the_website_logo_or_clears_it(self):
        conn = mock.MagicMock()
        rows = [{"id": 7, "website": "https://a.com"}, {"id": 8, "website": "https://b.com"}]
        conn.cursor.return_value.fetchall.return_value = rows
        logos = {"https://a.com": {"logo_url": "https://a.com/logo.png"},
                 "https://b.com": {"logo_url": "https://scontent.fbcdn.net/x.jpg"}}
        n = ap.repair_expiring_logos(conn, scrape=lambda site, logo_only=False: logos[site])
        self.assertEqual(n, 2)
        updates = [c.args[1] for c in conn.cursor.return_value.execute.call_args_list if "UPDATE" in c.args[0]]
        self.assertEqual(updates, [("https://a.com/logo.png", 7), (None, 8)])
