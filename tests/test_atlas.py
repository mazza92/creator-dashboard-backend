"""Atlas: brand identity, contact kinds, eligibility levels, and Thanos obeying them (services.atlas)."""
import os
import unittest
from unittest.mock import MagicMock, patch

import psycopg2

from services.atlas import contacts as C
from services.atlas import eligibility as E
from services.atlas import identity as I
from services.atlas import store as S


def brand(i, **kw):
    base = {"id": i, "brand_name": f"Brand {i}", "website": f"https://brand{i}.com", "category": "skincare",
            "description": "Clean skincare.", "hero_product": "Serum", "contact_email": f"pr@brand{i}.com",
            "email_status": "valid", "email_bounce_count": 0, "status": "published", "logo_url": "x", "pitches": 0}
    base.update(kw)
    return base


class IdentityTests(unittest.TestCase):
    def test_site_key_drops_www_and_regional_shop_subdomains(self):
        self.assertEqual(I.site_key("https://us.nakedsundays.com/x"), "nakedsundays.com")
        self.assertEqual(I.site_key("www.Brand.co.uk"), "brand.co.uk")
        self.assertEqual(I.site_key("shop.brand.com"), "brand.com")

    def test_shared_platform_hosts_are_never_an_identity(self):
        for url in ("https://linktr.ee/brand", "https://www.amazon.com/stores/x", "https://brand.myshopify.com"):
            self.assertEqual(I.site_key(url), "", url)

    def test_core_name_strips_region_and_punctuation(self):
        self.assertEqual(I.core_name("AKT London (US)"), "aktlondon")
        self.assertEqual(I.core_name("Cooki Haircare"), I.core_name("Cookihaircare"))
        self.assertEqual(I.core_name("M·A·C Cosmetics"), "maccosmetics")
        self.assertEqual(I.core_name("Glow UK"), "glow")

    def test_same_site_same_inbox_is_one_brand_and_the_published_most_pitched_row_stays(self):
        rows = [brand(1, brand_name="AKT London", website="aktlondon.com", contact_email="pr@aktlondon.com"),
                brand(2, brand_name="AKT London (US)", website="https://us.aktlondon.com",
                      contact_email="pr@aktlondon.com", pitches=9)]
        self.assertEqual(I.duplicate_map(rows), {1: 2})

    def test_regional_teams_with_their_own_inbox_are_kept(self):
        rows = [brand(1, website="naked.com", contact_email="pr@naked.com"),
                brand(2, website="us.naked.com", contact_email="usa-pr@naked.com")]
        self.assertEqual(I.duplicate_map(rows), {})

    def test_spelling_variants_with_one_inbox_merge_even_on_other_sites(self):
        rows = [brand(5, brand_name="Cooki Haircare", website="cookihaircare.com", contact_email="hi@cooki.com"),
                brand(9, brand_name="Cookihaircare", website="cooki.shop", contact_email="hi@cooki.com",
                      status="draft")]
        self.assertEqual(I.duplicate_map(rows), {9: 5})

    def test_a_row_without_inbox_folds_into_its_site(self):
        rows = [brand(1, website="glow.com"), brand(2, website="www.glow.com", contact_email=None)]
        self.assertEqual(I.duplicate_map(rows), {2: 1})

    def test_unrelated_brands_on_linktree_never_merge(self):
        rows = [brand(1, website="linktr.ee/a", contact_email=None), brand(2, website="linktr.ee/b", contact_email=None)]
        self.assertEqual(I.duplicate_map(rows), {})


class ContactTests(unittest.TestCase):
    def test_kinds(self):
        cases = {
            "ugc@glossier.com": C.CREATOR, "partnerships@x.co": C.CREATOR, "influencer.team@x.co": C.CREATOR,
            "creatorpartnerships@x.co": C.CREATOR, "marketing@x.com": C.MARKETING, "comms@x.com": C.MARKETING,
            "social.media@x.com": C.MARKETING, "pr@glossier.com": C.PR, "press@x.com": C.PR, "info@x.com": C.GENERIC,
            "support@x.com": C.SUPPORT, "jane@brand.com": C.PERSON, "owner@gmail.com": C.PERSON,
            "hello@sentry.zipify.com": C.JUNK, "privacy@x.com": C.JUNK, "careers@x.com": C.JUNK,
            "no-reply@x.com": C.JUNK, "x@newcollab.co": C.JUNK, "help@affilinks.io": C.JUNK,
            "not an email": C.JUNK, "": C.MISSING, None: C.MISSING,
        }
        for email, kind in cases.items():
            self.assertEqual(C.classify(email)[0], kind, email)


class UgcFirstRankingTests(unittest.TestCase):
    """Dec 2026 pivot from PR to UGC: creator team first, then marketing / communications, then PR."""

    def test_atlas_order_and_radar_ranks_agree(self):
        from services.radar_contact import email_rank, hunter_rank
        ranked = ["ugc@x.com", "marketing@x.com", "pr@x.com", "hello@x.com"]
        self.assertEqual([C.classify(e)[0] for e in ranked], [C.CREATOR, C.MARKETING, C.PR, C.GENERIC])
        ranks = [email_rank(e) for e in ranked]
        self.assertEqual(ranks, sorted(ranks))
        self.assertLess(hunter_rank({"value": "ana@x.com", "position": "Influencer Marketing Manager"}),
                        hunter_rank({"value": "bo@x.com", "department": "communication"}))
        self.assertLess(hunter_rank({"value": "bo@x.com", "department": "communication"}),
                        hunter_rank({"value": "cy@x.com", "position": "PR Manager"}))


class EligibilityTests(unittest.TestCase):
    def test_a_clean_brand_is_pitchable_whatever_its_ads(self):
        out = E.evaluate(brand(1))
        self.assertEqual((out["level"], out["reasons"], out["contact_kind"]), (E.PITCHABLE, [], C.PR))

    def test_support_and_generic_inboxes_stay_pitchable(self):
        # Dec 2026: support 0.66% / generic 0.41% replies. Ranked lower by Thanos, never blocked here.
        for email in ("support@brand1.com", "info@brand1.com"):
            self.assertEqual(E.evaluate(brand(1, contact_email=email))["level"], E.PITCHABLE)

    def test_no_usable_inbox_keeps_the_brand_in_the_directory_only(self):
        for kw in ({"contact_email": "hello@sentry.zipify.com"}, {"contact_email": None},
                   {"email_status": "invalid"}, {"email_status": "bounced"}, {"email_status": "do_not_contact"},
                   {"email_bounce_count": 1, "email_status": "unverified"}):
            out = E.evaluate(brand(1, **kw))
            self.assertEqual(out["level"], E.DIRECTORY, kw)
            self.assertTrue(out["reasons"], kw)

    def test_bounced_then_re_verified_is_pitchable_again(self):
        self.assertEqual(E.evaluate(brand(1, email_bounce_count=1, email_status="valid"))["level"], E.PITCHABLE)

    def test_not_a_store_of_its_own(self):
        out = E.evaluate(brand(1, website="https://linktr.ee/brand1"))
        self.assertEqual(out["level"], E.DIRECTORY)

    def test_shadow_run_false_positives_stay_pitchable(self):
        # Dec 2026 shadow run: these had replied to creators, or were flagged on a word alone.
        cases = [brand(1, website="https://aniise.myshopify.com"), brand(2, website=None),
                 brand(3, brand_name="Betting on the Wedding", category="lifestyle", description="Wedding favours"),
                 brand(4, brand_name="Therapetmd", category="pet", description="Vapor therapy for pets")]
        for b in cases:
            self.assertEqual(E.evaluate(b)["level"], E.PITCHABLE, b["brand_name"])
        self.assertEqual(E.evaluate(brand(5, description="Disposable vape pens"))["level"], E.HIDDEN)
        self.assertEqual(E.evaluate(brand(6, website="https://amazon.com/stores/x"))["level"], E.DIRECTORY)

    def test_admin_override(self):
        cbd = brand(1, brand_name="Hemp Co", description="CBD oil")
        self.assertEqual(E.evaluate(cbd)["level"], E.HIDDEN)
        self.assertEqual(E.evaluate(cbd, override="approved")["level"], E.PITCHABLE)
        self.assertEqual(E.evaluate(brand(2), override="rejected")["level"], E.HIDDEN)
        self.assertEqual(E.evaluate(brand(3, contact_email=None), override="approved")["level"], E.DIRECTORY)

    def test_duplicates_and_unsafe_brands_are_hidden(self):
        self.assertEqual(E.evaluate(brand(2), duplicate_of=1)["level"], E.HIDDEN)
        unsafe = E.evaluate(brand(3, brand_name="Kush CBD Gummies", description="CBD gummies"))
        self.assertEqual(unsafe["level"], E.HIDDEN)
        self.assertTrue(any(r.startswith("unsafe") for r in unsafe["reasons"]))

    def test_compute_all_resolves_duplicates_across_the_directory(self):
        out = S.compute_all([brand(1, website="glow.com"), brand(2, website="glow.com", contact_email="pr@glow.com"),
                             brand(3, contact_email="careers@brand3.com")])
        self.assertEqual(out[1]["level"], E.PITCHABLE)
        self.assertEqual(out[2]["level"], E.PITCHABLE)       # same site, its own inbox: a regional team, kept
        self.assertEqual(out[3]["level"], E.DIRECTORY)


class ShadowModeTests(unittest.TestCase):
    def test_shadow_by_default_until_switched_on(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ATLAS_ENFORCE", None)
            self.assertEqual(S.enforced(), S.ENFORCE_DEFAULT)
        with patch.dict(os.environ, {"ATLAS_ENFORCE": "1"}):
            self.assertTrue(S.enforced())


class ThanosObeysAtlasTests(unittest.TestCase):
    def test_sql_joins_eligibility_when_on(self):
        from services.thanos import engine as T
        on = T.candidates_sql("email", categories=True, reach_cap=True, only_ids=False, fresh=False, atlas=True)
        self.assertIn("LEFT JOIN brand_eligibility be", on)
        self.assertIn("COALESCE(be.level, 'pitchable') <> 'hidden'", on)
        self.assertIn("COALESCE(be.level, 'pitchable') = 'pitchable'", on)
        off = T.candidates_sql("email", categories=True, reach_cap=True, only_ids=False, fresh=False)
        self.assertNotIn("brand_eligibility", off)

    def test_kill_switch_and_missing_table_rank_as_before(self):
        from services.thanos import engine as T
        with patch.dict(os.environ, {"ATLAS_ENFORCE": "0"}):
            self.assertFalse(T._atlas_on(MagicMock()))
        os.environ["ATLAS_ENFORCE"] = "1"
        self.addCleanup(os.environ.pop, "ATLAS_ENFORCE", None)
        conn = MagicMock()
        conn.cursor.return_value.fetchone.return_value = (False,)
        self.assertFalse(T._atlas_on(conn))
        conn.cursor.return_value.fetchone.return_value = (True,)
        self.assertTrue(T._atlas_on(conn))


class AdminCategoryWinsTests(unittest.TestCase):
    def test_ai_never_overrides_an_admin_category(self):
        from services.brand_profile_ai import profile_updates
        result = {"category": "fashion", "category_confidence": "high", "category_reason": "clothes",
                  "description": "New text"}
        admin = profile_updates({"id": 1, "category": "skincare", "category_confidence": "admin"}, result,
                                overwrite=True)
        self.assertNotIn("category", admin)
        self.assertNotIn("category_confidence", admin)
        ai = profile_updates({"id": 1, "category": "skincare", "category_confidence": "low"}, result)
        self.assertEqual(ai["category"], "fashion")


SCHEMA = "atlas_t"


def _conn():
    return psycopg2.connect(host=os.getenv("DB_HOST"), port=os.getenv("DB_PORT"), dbname=os.getenv("DB_NAME"),
                            user=os.getenv("DB_USER"), password=os.getenv("DB_PASSWORD") or None,
                            options=f"-c search_path={SCHEMA}")


class RecomputeDb(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            boot = psycopg2.connect(host=os.getenv("DB_HOST"), port=os.getenv("DB_PORT"),
                                    dbname=os.getenv("DB_NAME"), user=os.getenv("DB_USER"),
                                    password=os.getenv("DB_PASSWORD") or None)
        except Exception as err:
            raise unittest.SkipTest(f"no db: {err}")
        boot.autocommit = True
        boot.cursor().execute(f"""
            DROP SCHEMA IF EXISTS {SCHEMA} CASCADE; CREATE SCHEMA {SCHEMA}; SET search_path TO {SCHEMA};
            CREATE TABLE pr_brands (id int PRIMARY KEY, brand_name text, website text, category text,
                description text, hero_product text, contact_email text, email_status text,
                email_bounce_count int, status text, logo_url text);
            CREATE TABLE polly_timeline_events (id serial PRIMARY KEY, creator_id int, brand_id int,
                event_type text, occurred_at timestamptz DEFAULT NOW());
        """)
        boot.close()

    @classmethod
    def tearDownClass(cls):
        c = _conn()
        c.autocommit = True
        c.cursor().execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        c.close()

    def setUp(self):
        S._READY = False
        self.conn = _conn()
        cur = self.conn.cursor()
        cur.execute("DROP TABLE IF EXISTS brand_eligibility; DELETE FROM pr_brands; DELETE FROM polly_timeline_events")
        rows = [
            (1, "Glow", "https://glow.com", "pr@glow.com", "valid", "published"),
            (2, "Glow (US)", "https://us.glow.com", "pr@glow.com", "valid", "published"),
            (3, "Junky", "https://junky.com", "hello@sentry.zipify.com", "valid", "published"),
            (4, "Quiet", "https://quiet.com", "info@quiet.com", "unverified", "published"),
        ]
        for i, name, site, email, status, st in rows:
            cur.execute("""INSERT INTO pr_brands (id, brand_name, website, category, description, hero_product,
                           contact_email, email_status, email_bounce_count, status, logo_url)
                           VALUES (%s, %s, %s, 'skincare', 'Skincare.', 'Serum', %s, %s, 0, %s, 'x')""",
                        (i, name, site, email, status, st))
        cur.execute("INSERT INTO polly_timeline_events (creator_id, brand_id, event_type) VALUES (7, 2, 'pitch_sent')")
        self.conn.commit()

    def tearDown(self):
        self.conn.close()

    def test_recompute_writes_levels_and_summary(self):
        out = S.recompute(self.conn)
        self.assertEqual(out["brands"], 4)
        self.assertEqual(out["levels"], {"pitchable": 2, "hidden": 1, "directory": 1})
        self.assertEqual(S.level_of(self.conn, 1)["duplicate_of"], 2)    # 2 was pitched: it stays
        self.assertEqual(S.level_of(self.conn, 3)["contact_kind"], "junk")
        summary = S.summary(self.conn)
        self.assertEqual(summary["published"], 4)
        self.assertEqual(summary["levels"]["hidden"], 1)
        self.assertEqual(summary["enforced"], S.enforced())
        again = S.recompute(self.conn)
        self.assertEqual(again["changed"], 0)                                # idempotent

    def test_thanos_check_sees_the_table(self):
        from services.thanos import engine as T
        os.environ["ATLAS_ENFORCE"] = "1"
        self.addCleanup(os.environ.pop, "ATLAS_ENFORCE", None)
        self.assertFalse(T._atlas_on(self.conn))
        S.recompute(self.conn)
        self.assertTrue(T._atlas_on(self.conn))
