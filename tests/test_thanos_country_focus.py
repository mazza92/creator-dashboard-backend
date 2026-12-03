import unittest

from services.thanos import country_focus as CF
from services.thanos import model as M


class SetFocus(unittest.TestCase):
    def test_words_creators_use(self):
        for said in ("Canada", "canadian", "Canadian brands", "CA"):
            self.assertEqual(CF.set_focus({}, said)[1], "CA", said)
        self.assertEqual(CF.set_focus({}, "UK brands only".replace(" only", ""))[1], "GB")
        notes, code = CF.set_focus({"brand_country": "CA", "x": 1}, "any")
        self.assertEqual((code, notes), (None, {"x": 1}))
        notes, code = CF.set_focus({"brand_country": "CA"}, "Narnia")
        self.assertEqual(code, "CA")  # unknown country: nothing changes


class Match(unittest.TestCase):
    def test_levels(self):
        self.assertEqual(CF.match({"website": "https://organisednutrition.ca"}, "CA"), "home")
        self.assertEqual(CF.match({"website": "glow.com", "regions": ["Canada"]}, "CA"), "home")
        self.assertEqual(CF.match({"website": "glow.com", "regions": ["US", "Canada", "UK"]}, "CA"), "ships")
        self.assertEqual(CF.match({"website": "glow.com", "regions": ["Worldwide"]}, "CA"), "ships")
        self.assertEqual(CF.match({"website": "glow.com", "regions": ["US"]}, "CA"), "no")
        self.assertEqual(CF.match({"website": "glow.com"}, "CA"), "unknown")
        self.assertEqual(CF.match({"website": "https://www.brand.co.uk/shop"}, "GB"), "home")

    def test_sql_params(self):
        p = CF.sql_params("CA")
        self.assertIn("%.ca", p["focus_sites"])
        self.assertIn('%"Canada"%', p["focus_regions"])
        self.assertEqual(CF.sql_params(""), {"focus_sites": ["__none__"], "focus_regions": ["__none__"]})


class Scoring(unittest.TestCase):
    def test_home_brand_outranks_a_brand_that_doesnt_ship_there(self):
        def p(focus):
            facts = M.Facts(name="Glow", email="creators@glow.co", region_ok=False, country_focus=focus)
            return M.score(facts, 5000, M.Evidence(), M.Evidence(), M.Evidence(), M.Evidence()).p
        self.assertGreater(p(CF.MULTIPLIER["home"]), p(None))
        self.assertLess(p(CF.MULTIPLIER["no"]), p(None))


if __name__ == "__main__":
    unittest.main()
