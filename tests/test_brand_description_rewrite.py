"""Thin brand descriptions are rewritten from the brand's own site, and only when the rewrite is grounded."""

import os
import unittest

import psycopg2

from services import brand_description_rewrite as R

SITE = """<html><head><title>Pretty Farm Girl | Tallow Skincare</title>
<meta name="description" content="Handmade tallow balm, goat milk soap and whipped body butter made in small batches on our Ohio farm.">
<script type="application/ld+json">{"@type":"Organization","description":"Pretty Farm Girl makes tallow skincare for sensitive skin."}</script>
</head><body><nav>Shop Cart</nav><h1>Simple skincare from the farm</h1>
<p>Our grass-fed tallow balm soothes dry and sensitive skin, and our goat milk soap is gentle enough for the whole family.</p>
<footer>Copyright</footer></body></html>"""

GOOD = ("Pretty Farm Girl makes small-batch tallow skincare on an Ohio farm. Its grass-fed tallow balm, goat milk "
        "soap and whipped body butter are made for dry and sensitive skin, and gentle enough for the whole family.")

SCHEMA = "desc_rewrite_t"


class CheckTests(unittest.TestCase):
    def test_site_text_keeps_the_brands_words_and_drops_navigation(self):
        text = R.site_text(SITE)
        self.assertIn("goat milk soap", text)
        self.assertIn("tallow skincare for sensitive skin", text)
        self.assertNotIn("Shop Cart", text)

    def test_grounded_plain_rewrite_passes(self):
        self.assertEqual(R.check(GOOD, "Pretty Farm Girl", R.site_text(SITE)), [])

    def test_hype_prices_and_invented_claims_fail(self):
        src = R.site_text(SITE)
        self.assertIn("hype", R.check(GOOD.replace("small-batch", "the best small-batch"), "Pretty Farm Girl", src))
        self.assertIn("url_or_price", R.check(GOOD + " Prices start at $12.", "Pretty Farm Girl", src))
        invented = ("Pretty Farm Girl creates vegan collagen serums, retinol night creams and SPF moisturisers "
                    "for anti-ageing routines, sold in pharmacies across Europe and Asia since 1998 by dermatologists.")
        self.assertIn("not_grounded", R.check(invented, "Pretty Farm Girl", src))
        self.assertIn("length", R.check("Pretty Farm Girl makes tallow balm.", "Pretty Farm Girl", src))

    def test_rewrite_one_reasons(self):
        self.assertEqual(R.rewrite_one({"website": "x"}, fetch=lambda u: (None, u), llm=None)[1], "site_unreachable")
        desc, why = R.rewrite_one({"website": "x", "brand_name": "Pretty Farm Girl"},
                                  fetch=lambda u: (SITE, u), llm=lambda s, u, max_tokens=0: {"description": GOOD})
        self.assertEqual((desc, why), (GOOD, "ok"))
        _, why = R.rewrite_one({"website": "x", "brand_name": "Pretty Farm Girl"},
                               fetch=lambda u: (SITE, u), llm=lambda s, u, max_tokens=0: {"description": ""})
        self.assertEqual(why, "model_declined")


class BatchTests(unittest.TestCase):
    def setUp(self):
        try:
            boot = psycopg2.connect(host=os.getenv("DB_HOST"), port=os.getenv("DB_PORT"), dbname=os.getenv("DB_NAME"),
                                    user=os.getenv("DB_USER"), password=os.getenv("DB_PASSWORD") or None)
        except Exception as err:
            raise unittest.SkipTest(f"no db: {err}")
        boot.autocommit = True
        boot.cursor().execute(f"""DROP SCHEMA IF EXISTS {SCHEMA} CASCADE; CREATE SCHEMA {SCHEMA}; SET search_path TO {SCHEMA};
            CREATE TABLE pr_brands (id SERIAL PRIMARY KEY, brand_name TEXT, category TEXT, website TEXT, description TEXT,
                                    status TEXT);
            INSERT INTO pr_brands (brand_name, website, description, status) VALUES
              ('Pretty Farm Girl', 'https://prettyfarmgirl.com', 'Pretty Farm Girl makes skincare.', 'published'),
              ('Long Enough', 'https://long.com', '{"x" * 200}', 'published'),
              ('Draft Co', 'https://draft.com', 'short', 'draft'),
              ('Down Site', 'https://down.com', 'short', 'published');""")
        boot.close()
        R._COLUMNS_READY = False
        self.conn = psycopg2.connect(host=os.getenv("DB_HOST"), port=os.getenv("DB_PORT"), dbname=os.getenv("DB_NAME"),
                                     user=os.getenv("DB_USER"), password=os.getenv("DB_PASSWORD") or None,
                                     options=f"-c search_path={SCHEMA}")

    def tearDown(self):
        self.conn.close()
        c = psycopg2.connect(host=os.getenv("DB_HOST"), port=os.getenv("DB_PORT"), dbname=os.getenv("DB_NAME"),
                             user=os.getenv("DB_USER"), password=os.getenv("DB_PASSWORD") or None)
        c.autocommit = True
        c.cursor().execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        c.close()
        R._COLUMNS_READY = False

    def test_only_thin_published_brands_are_rewritten_and_the_old_text_is_kept(self):
        fetch = lambda u: (SITE, u) if "prettyfarmgirl" in u else (None, u)  # noqa: E731
        out = R.rewrite_batch(self.conn, fetch=fetch, llm=lambda s, u, max_tokens=0: {"description": GOOD}, workers=1)
        self.assertEqual((out["tried"], out["rewritten"]), (2, 1))
        self.assertEqual(out["reasons"], {"ok": 1, "site_unreachable": 1})
        cur = self.conn.cursor()
        cur.execute("SELECT description, description_prev, description_rewritten_at IS NOT NULL FROM pr_brands "
                    "WHERE brand_name = 'Pretty Farm Girl'")
        self.assertEqual(cur.fetchone(), (GOOD, "Pretty Farm Girl makes skincare.", True))
        again = R.rewrite_batch(self.conn, fetch=fetch, llm=lambda s, u, max_tokens=0: {"description": GOOD})
        self.assertEqual(again["tried"], 0)  # done, and the unreachable one waits RETRY_DAYS


if __name__ == "__main__":
    unittest.main()
