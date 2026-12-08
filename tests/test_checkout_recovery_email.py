"""The reminder after a Pro checkout that didn't go through shows the creator's own lined-up brands and the daily run."""
import unittest

from services import checkout_recovery as CR

BRANDS = [{"brand": {"name": "Forme.Science (US)", "category": "fitness", "regions": "US",
                     "logo_url": "https://cdn.example.com/forme.png"}, "why": "Gifts creators and runs creator content"},
          {"brand": {"name": "Anua", "category": "beauty", "logo_url": ""}, "why": "Hot: running creator-style ads now"},
          {"brand": {"name": "SKIN1004", "category": "beauty"}, "description": "Centella skincare"},
          {"brand": {"name": "Rhode", "category": "beauty"}, "why": "x"}]


class SecondEmailTests(unittest.TestCase):
    def test_personal_brands_lead_the_email(self):
        m = CR.second_email("Maya", "https://app/finish", "https://u", BRANDS, more=9)
        self.assertEqual(m["subject"], "Your pitches to Forme.Science and Anua are ready to go")  # no "(US)"
        html = m["html"]
        for text in ("3 brands are waiting for your pitch", "Maya, your checkout didn't finish", "Forme.Science",
                     "Gifts creators and runs creator content", "follows up once", "Start my assistant",
                     "Card declined?", "$19/mo, cancel anytime", "https://app/finish"):
            self.assertIn(text, html)
        self.assertNotIn("Rhode", html)  # three cards at most
        self.assertNotIn("day 10", html)  # the default is one follow-up
        self.assertIn('src="https://cdn.example.com/forme.png"', html)
        self.assertIn(">A<", html.replace(" ", ""))  # Anua has no logo: initials

    def test_no_brands_falls_back_to_the_steps(self):
        m = CR.second_email("", "https://app/finish", "", [], 0)
        self.assertEqual(m["subject"], "Still want Polly sending your pitches?")
        self.assertIn("Your assistant is ready", m["html"])
        self.assertIn("Your checkout didn't finish", m["html"])
        self.assertIn("Polly finds brands for you every morning", m["html"])

    def test_names_are_escaped(self):
        m = CR.second_email("<b>", "https://x", "", [{"brand": {"name": "A&B <i>"}, "why": "<script>"}], 0)
        self.assertNotIn("<script>", m["html"])
        self.assertIn("A&amp;B &lt;i&gt;", m["html"])

    def test_lined_up_never_raises(self):
        def boom(conn, cid, size=12):
            raise RuntimeError("db down")

        class Conn:
            def rollback(self):
                pass
        self.assertEqual(CR.lined_up(Conn(), 1, matches_fn=boom)["brands"], [])
        got = CR.lined_up(Conn(), 1, matches_fn=lambda c, i, size=12: {"brands": BRANDS})
        self.assertEqual((len(got["brands"]), got["more"]), (3, 1))


if __name__ == "__main__":
    unittest.main()
