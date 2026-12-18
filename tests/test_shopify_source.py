"""Atlas Shopify source: what we read from a store, what we keep, and a run end to end (no network)."""
import io
import unittest
import zipfile
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

from services.atlas import shopify_source as sh

NOW = datetime(2026, 12, 15, tzinfo=timezone.utc)
HTML = """<header><a href="/"><img class="header__heading-logo" src="//cdn.shop/logo.png"></a></header>
<footer><a href="https://www.instagram.com/glowbrand/">IG</a><a href="https://instagram.com/p/abc">post</a>
<a href="https://www.tiktok.com/@glowbrand">TT</a></footer>"""


def _rec(**o):
    r = {"domain": "glowbrand.com", "name": "Glow Brand", "description": "Clean skincare", "instagram": "glowbrand",
         "products": 24, "latest": "2026-11-20T10:00:00Z", "text": "serum cream cleanser", "niche": "beauty",
         "hero": "Glow Serum", "logo": "https://cdn.shop/logo.png", "email": "hello@glowbrand.com", "tiktok": None,
         "country": "US", "rank": 45000}
    r.update(o)
    return r


class Helpers(unittest.TestCase):
    def test_logo_and_socials_from_a_shopify_homepage(self):
        self.assertEqual(sh.logo_from_html(HTML), "https://cdn.shop/logo.png")
        self.assertEqual(sh.socials_from_html(HTML), {"instagram": "glowbrand", "tiktok": "glowbrand"})

    def test_niche_needs_real_evidence(self):
        self.assertEqual(sh.niche_of("vitamin C serum, night cream, gentle cleanser, SPF 50")[0], "beauty")
        self.assertIsNone(sh.niche_of("FRITZ!Box DSL router bundle")[0])

    def test_email_prefers_the_brands_own_inbox_over_an_app_vendor(self):
        self.assertEqual(sh.pick_email(["support@gist-apps.com", "support@rhinousainc.com"], "rhinousainc.com"),
                         "support@rhinousainc.com")
        self.assertEqual(sh.pick_email(["hello@glowbrand.com", "pr@glowbrand.com"], "www.glowbrand.com"), "pr@glowbrand.com")
        self.assertIsNone(sh.pick_email(["noreply@glowbrand.com", "logo@2x.png"], "glowbrand.com"))
        self.assertEqual(sh.pick_email(["dataprivacy@leatherology.com", "info@leatherology.com"], "leatherology.com"),
                         "info@leatherology.com")
        self.assertEqual(sh.pick_email(["u003esupport@rhinousainc.com"], "rhinousainc.com"), "support@rhinousainc.com")

    def test_keep_only_consumer_brands_with_a_real_catalogue(self):
        self.assertEqual(sh.keep(_rec(), NOW), (True, ""))
        self.assertFalse(sh.keep(_rec(products=3), NOW)[0])
        self.assertFalse(sh.keep(_rec(latest="2024-01-01T00:00:00Z"), NOW)[0])
        self.assertFalse(sh.keep(_rec(instagram=None), NOW)[0])
        self.assertFalse(sh.keep(_rec(niche=None), NOW)[0])
        self.assertEqual(sh.keep(_rec(name="Military Fasteners", description="wholesale fasteners"), NOW)[1],
                         "not a consumer brand for creators")

    def test_keep_only_target_markets_and_not_giant_retailers(self):
        """Dec 18 2026 review: Pakistani / South African chains and Toys"R"Us-size retailers were getting in."""
        self.assertEqual(sh.keep(_rec(country="PK"), NOW), (False, "outside target markets (PK)"))
        self.assertEqual(sh.keep(_rec(country=None), NOW), (False, "store country unknown"))
        self.assertTrue(sh.keep(_rec(country="gb"), NOW)[0])
        self.assertTrue(sh.keep(_rec(country="FR"), NOW)[0])
        self.assertEqual(sh.keep(_rec(rank=8000), NOW), (False, "large retailer (rarely answers creators)"))
        self.assertTrue(sh.keep(_rec(rank=None), NOW)[0])

    def test_intake_carries_market_and_rank(self):
        p = sh.to_intake(_rec(country="GB"))
        self.assertEqual((p["regions"], p["web_rank"]), (["UK"], 45000))
        self.assertIsNone(sh.to_intake(_rec(country="ZA"))["regions"])

    def test_ranks_for_reads_only_the_wanted_domains(self):
        text = "1,google.com\n15000,www.toysrus.com\n52000,glowbrand.com\n"
        self.assertEqual(sh.ranks_for(text, ["toysrus.com", "glowbrand.com", "missing.com"]),
                         {"toysrus.com": 15000, "glowbrand.com": 52000})

    def test_intake_payload_is_idempotent_per_site(self):
        p = sh.to_intake(_rec())
        self.assertEqual((p["website"], p["idempotency_key"], p["instagram_handle"]),
                         ("https://glowbrand.com", "shopify:glowbrand.com", "glowbrand"))


def _tranco(rows):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("top-1m.csv", "\n".join(f"{r},{d}" for r, d in rows))
    return buf.getvalue()


class Run(unittest.TestCase):
    def test_slice_skip_known_inspect_keep_submit_and_advance(self):
        rows = [(30000, "known.com"), (30001, "glowbrand.com"), (30002, "router.com"), (30003, "notshopify.com")]
        looks = {"glowbrand.com": _rec(), "router.com": _rec(domain="router.com", niche=None)}
        conn = MagicMock()
        submitted = []
        with patch.object(sh, "ensure_table"), patch("services.atlas.intake.ensure_table"), \
                patch("services.atlas.intake.known_sites", return_value=["known.com"]), \
                patch.object(sh, "_state", return_value={"next_rank": 30000}), \
                patch.object(sh, "_created_today", return_value=0), \
                patch.object(sh, "backfill_drafts", return_value={"checked": 0}):
            out = sh.run(conn, batch=4, fetch_list=lambda: _tranco(rows), inspect_fn=lambda d: looks.get(d),
                         submit_fn=lambda c, item, src: (submitted.append((item, src)) or {"outcome": "created"}))
        self.assertEqual(out["skipped_known"], 1)
        self.assertEqual((out["checked"], out["shopify"], out["created"], out["next_rank"]), (3, 2, 1, 30004))
        self.assertEqual(out["rejected"], {"no creator niche": 1})
        self.assertEqual([(i["brand_name"], s) for i, s in submitted], [("Glow Brand", "shopify")])

    def test_daily_cap_stops_the_run(self):
        with patch.object(sh, "ensure_table"), patch("services.atlas.intake.ensure_table"), \
                patch.object(sh, "_state", return_value={"next_rank": 5000}), \
                patch.object(sh, "_created_today", return_value=sh.MAX_CREATED_PER_DAY):
            self.assertEqual(sh.run(MagicMock())["skipped"], "daily cap reached")


if __name__ == "__main__":
    unittest.main()
