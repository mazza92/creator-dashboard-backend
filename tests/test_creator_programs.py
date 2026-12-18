"""Creator programs (Creator Ads) first deploy: draft at step 1, pending review on submit, founder email, invites."""
import os
import unittest
from unittest import mock

from services import creator_programs as cp

BODY = {"website": "https://www.GlossyPops.com/shop", "email": "maya@glossypops.com", "contact_name": "Maya Chen",
        "creator": "@AlexaLuxeBeauty", "brand": {"name": "Glossy Pops", "category": "Beauty", "instagram": "instagram.com/glossypops",
                                                 "logo_url": "http://insecure.example/logo.png"},
        "featured_products": ["Juicy Gloss Trio"], "countries": ["US"], "model": "spend", "rate": 10,
        "brief": "Show the gloss in the first 3 seconds.", "must_haves": ["Vertical 9:16"], "platforms": ["Meta", "TikTok"],
        "cta": "creator-program-block"}


class Pure(unittest.TestCase):
    def test_clean_site_keeps_only_public_hostnames(self):
        self.assertEqual(cp.clean_site("https://www.GlossyPops.com/shop?x=1"), "glossypops.com")
        for bad in ("localhost", "http://127.0.0.1", "intranet.local", "foo", "", "http://user@10.0.0.1/x"):
            self.assertEqual(cp.clean_site(bad), "", bad)

    def test_fields_validated(self):
        f = cp.clean_fields(BODY)
        self.assertEqual((f["website"], f["creator_username"], f["rate"]), ("glossypops.com", "alexaluxebeauty", 10.0))
        self.assertEqual(f["brand"]["instagram"], "@glossypops")
        self.assertEqual(f["brand"]["logo_url"], "")  # only https logos
        with self.assertRaises(cp.ProgramError):
            cp.clean_fields({**BODY, "email": "maya@gmail.com"})
        with self.assertRaises(cp.ProgramError):
            cp.clean_fields({**BODY, "contact_name": " "})
        self.assertEqual(cp.clean_fields({**BODY, "rate": 99})["rate"], 50)

    def test_products_from_shopify_json(self):
        out = cp.products_from_json([{"title": "Juicy Gloss Trio", "images": [{"src": "https://cdn.shop/a.jpg"}],
                                      "variants": [{"price": "24.00"}]}, {"title": ""}])
        self.assertEqual(out, [{"title": "Juicy Gloss Trio", "price": "$24", "image": "https://cdn.shop/a.jpg"}])

    def test_founder_email(self):
        subject, html = cp.founder_email_for({**cp.clean_fields(BODY), "id": 3, "invites": ["@skinbyjade"]})
        self.assertEqual(subject, "New creator program: Glossy Pops -> @alexaluxebeauty (10% of ad spend)")
        for text in ("maya@glossypops.com", "Juicy Gloss Trio", "@skinbyjade", "pending review"):
            self.assertIn(text, html)

    def test_private_hosts_are_not_fetched(self):
        with mock.patch("socket.getaddrinfo", return_value=[(0, 0, 0, "", ("10.1.2.3", 443))]):
            self.assertFalse(cp.public_host("evil.example"))
        with mock.patch("socket.getaddrinfo", return_value=[(0, 0, 0, "", ("93.184.216.34", 443))]):
            self.assertTrue(cp.public_host("example.com"))


@unittest.skipUnless(os.getenv("DB_HOST"), "needs the test database")
class Flow(unittest.TestCase):
    def setUp(self):
        import psycopg2
        self.conn = psycopg2.connect(host=os.getenv("DB_HOST"), port=os.getenv("DB_PORT"), dbname=os.getenv("DB_NAME"),
                                     user=os.getenv("DB_USER"), password=os.getenv("DB_PASSWORD") or None)
        cp._READY = False
        cp.ensure_table(self.conn)

    def tearDown(self):
        self.conn.rollback()
        cur = self.conn.cursor()
        cur.execute("DELETE FROM creator_programs WHERE email = 'maya@glossypops.com'")
        cur.execute("DELETE FROM creator_program_events WHERE ip = '203.0.113.9'")
        self.conn.commit()
        self.conn.close()

    def test_draft_then_submit_then_invites(self):
        sent = []
        mailer = lambda to, subject, html: sent.append(subject)  # noqa: E731
        with mock.patch.object(cp, "_creator_id", return_value=None):
            first = cp.save(self.conn, {**BODY, "stage": "details"}, ip="203.0.113.9", mailer=mailer)
            self.assertEqual(first["status"], "draft")
            self.assertEqual(sent, [])  # no alert for a draft
            done = cp.save(self.conn, {**BODY, "stage": "submit", "token": first["token"]}, ip="203.0.113.9", mailer=mailer)
        self.assertEqual((done["id"], done["status"]), (first["id"], "pending_review"))
        self.assertEqual(len(sent), 1)
        self.assertEqual(cp.add_invites(self.conn, first["token"], ["skinbyjade", "@thelipedit", "skinbyjade"])["invites"],
                         ["@skinbyjade", "@thelipedit"])
        self.assertEqual(cp.recent_events(self.conn, "203.0.113.9", "submit"), 1)
        listing = cp.admin_list(self.conn)
        mine = [p for p in listing["programs"] if p["id"] == first["id"]][0]
        self.assertEqual((mine["status"], mine["invites"]), ("pending_review", ["@skinbyjade", "@thelipedit"]))

    def test_unknown_token_is_404(self):
        with self.assertRaises(cp.ProgramError) as ctx:
            cp.add_invites(self.conn, "nope", ["x"])
        self.assertEqual(ctx.exception.status, 404)


class AiScan(unittest.TestCase):
    """Dec 18 2026: the scan copied newcollab.co's stale meta description and guessed 'Tech'. Gemini's read wins."""

    PROF = {"name": "Glossy Pops", "category": "Beauty", "category_confidence": "high", "is_consumer_brand": True,
            "description": "Glossy Pops makes juicy lip glosses for everyday shine.", "instagram": "glossypops",
            "tiktok": None, "products": ["Juicy Gloss Trio", "Plump Lip Oil"], "markets": ["US"]}

    def test_ai_read_overrides_scraped_guesses(self):
        out = {"name": "Shop Glossy Pops | Lip Gloss", "category": "Tech",
               "description": "Film headshot telling about your UGC journey", "instagram": "", "products": []}
        cp.apply_ai(out, self.PROF)
        self.assertEqual((out["name"], out["category"], out["description"]),
                         ("Glossy Pops", "Beauty", self.PROF["description"]))
        self.assertEqual((out["instagram"], out["hero_product"], out["country"], out["ai"]),
                         ("@glossypops", "Juicy Gloss Trio", "US", True))

    def test_low_confidence_keeps_category_and_b2b_is_other(self):
        out = {"category": "Beauty", "products": [{"title": "x"}]}
        cp.apply_ai(out, {**self.PROF, "category_confidence": "low"})
        self.assertEqual(out["category"], "Beauty")
        self.assertNotIn("hero_product", out)  # real store products already there
        out = {"category": "Tech"}
        cp.apply_ai(out, {**self.PROF, "is_consumer_brand": False})
        self.assertEqual(out["category"], "Other")

    def test_no_read_changes_nothing(self):
        out = {"category": "Beauty"}
        cp.apply_ai(out, None)
        self.assertEqual(out, {"category": "Beauty"})

    def test_lookup_uses_the_scanner(self):
        with mock.patch.object(cp, "_from_atlas", return_value=None), \
                mock.patch.object(cp, "public_host", return_value=True), \
                mock.patch("services.atlas.shopify_source.inspect", return_value=None), \
                mock.patch("services.atlas.shopify_source._get", return_value=None), \
                mock.patch.object(cp, "best_logo", return_value=""), \
                mock.patch.object(cp, "ai_profile", return_value=self.PROF):
            out = cp.lookup(mock.MagicMock(), "glossypops.com")
        self.assertEqual((out["category"], out["description"]), ("Beauty", self.PROF["description"]))


class Scanner(unittest.TestCase):
    def test_evidence_from_html(self):
        from services import brand_program_scanner as sc
        html = ("<html><head><title>Glossy Pops | Lip Gloss</title><meta name='description' content='Juicy glosses'>"
                "<script>var x=1</script></head><body><h1>Juicy Gloss Trio</h1>" + "<p>Shine all day.</p>" * 60
                + "<a href='https://instagram.com/glossypops'>IG</a><a href='https://www.tiktok.com/@glossypops'>TT</a>"
                "</body></html>")
        ev = sc.evidence("glossypops.com", html=html, products=[{"title": "Juicy Gloss Trio"}])
        self.assertEqual(ev["socials"], {"instagram": "glossypops", "tiktok": "glossypops"})
        self.assertEqual(ev["meta"]["title"], "Glossy Pops | Lip Gloss")
        self.assertNotIn("var x", ev["text"])
        self.assertEqual(ev["products"], ["Juicy Gloss Trio"])

    def test_scan_parses_gemini_json_and_never_raises(self):
        from services import brand_program_scanner as sc
        ev = {"website": "glossypops.com", "meta": {"title": "Glossy Pops"}, "text": "x" * 200, "products": []}
        ok = mock.MagicMock()
        ok.json.return_value = {"candidates": [{"content": {"parts": [{"text": '{"name": "Glossy Pops"}'}]}}]}
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "k"}), mock.patch("requests.post", return_value=ok), \
                mock.patch("services.gemini_usage.record_gemini_usage"):
            self.assertEqual(sc.scan(ev), {"name": "Glossy Pops"})
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "k"}), mock.patch("requests.post", side_effect=OSError("down")):
            self.assertIsNone(sc.scan(ev))
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": ""}):
            self.assertIsNone(sc.scan(ev))
