"""Dec 2026 onboarding revamp: what we learned, first brands, never-pitch."""
import unittest
from unittest import mock

from services import onboarding_preview as op


class Niches(unittest.TestCase):
    def test_detected_words_map_to_onboarding_ids(self):
        self.assertEqual(op._clean_niches(["makeup", "skincare", "lifestyle", "fashion"]), ["beauty", "skincare", "lifestyle"])
        self.assertEqual(op._clean_niches(["pets", "podcasts"]), ["pet", "lifestyle"])
        self.assertEqual(op._clean_niches(["other", None, ""]), [])


class BioDraft(unittest.TestCase):
    def test_built_from_facts_only(self):
        self.assertEqual(op._bio_draft("Maya", ["beauty", "skincare"], "", "US"),
                         "Beauty & skincare creator based in US.")
        self.assertEqual(op._bio_draft("Maya", ["beauty"], "Honest GRWMs and routine videos\nmore", ""),
                         "Beauty creator. Honest GRWMs and routine videos.")

    def test_skips_handles_emails_and_decorative_text(self):
        for raw in ["Email: me@x.com", "business inquiries only", "⨍ɑׁׅ֮꯱ׁׅ֒hׁׅ֮ꪱ", "@other_account"]:
            self.assertEqual(op._bio_draft("M", ["beauty"], raw, ""), "Beauty creator.")
        self.assertEqual(op._bio_draft("M", [], "anything", "US"), "")


class FitLabel(unittest.TestCase):
    def test_honest_labels(self):
        self.assertEqual(op._fit_label({"match_score": 82}), "Strong fit")
        self.assertEqual(op._fit_label({"match_score": 62, "thanos_level": 0}), "Strong fit")
        self.assertEqual(op._fit_label({"match_score": 60, "thanos_level": 2}), "Good fit")
        self.assertEqual(op._fit_label({"match_score": 30}), "Worth a try")


class NeverPitch(unittest.TestCase):
    def _run(self, notes, cats):
        saved = {}
        with mock.patch("services.polly_memory.load_thread", return_value={"notes": notes, "messages": []}), \
                mock.patch("services.polly_memory.save_thread",
                           side_effect=lambda c, cid, m, s, notes=None: saved.update(notes=notes)):
            keys = op.set_never_pitch(mock.MagicMock(), 7, cats)
        return keys, saved["notes"]

    def test_replaces_onboarding_choices_and_keeps_other_avoids(self):
        keys, notes = self._run({"prefs": {"avoid_categories": ["alcohol", "nails"]}}, ["household", "bogus", "pets"])
        self.assertEqual(keys, ["household", "pets"])
        self.assertEqual(notes["prefs"]["avoid_categories"], ["nails", "household", "pets"])
        _, notes = self._run({"prefs": {"avoid_categories": ["household"]}}, [])
        self.assertNotIn("avoid_categories", notes["prefs"])

    def test_household_brands_are_blocked(self):
        from services.polly_prefs import brand_blocked
        notes = {"prefs": {"avoid_categories": ["household"]}}
        self.assertTrue(brand_blocked({"name": "Kit & Kin", "category": "household cleaning"}, notes))
        self.assertFalse(brand_blocked({"name": "Glowbar", "category": "skincare"}, notes))


class PassedBrands(unittest.TestCase):
    def test_pass_brand_records_once(self):
        saved = {}
        with mock.patch("services.polly_memory.load_thread", return_value={"notes": {"passed_brand_ids": [5, 9]}}), \
                mock.patch("services.polly_memory.save_thread",
                           side_effect=lambda c, cid, m, s, notes=None: saved.update(notes=notes)):
            op.pass_brand(mock.MagicMock(), 7, 5)
        self.assertEqual(saved["notes"]["passed_brand_ids"], [9, 5])

    def test_thanos_never_suggests_a_removed_brand(self):
        from services.thanos import engine
        from services.thanos.profile import CreatorProfile
        prof = CreatorProfile(creator_id=7, notes={"passed_brand_ids": [42]})
        with mock.patch("services.thanos.niches._for_you_should_skip_brand", return_value=False):
            self.assertTrue(engine._blocked({"id": 42, "brand_name": "X"}, prof))
            self.assertFalse(engine._blocked({"id": 43, "brand_name": "Y"}, prof))


def test_first_brands_pipeline_counts_the_week(monkeypatch):
    from services import onboarding_preview as op
    import services.thanos as thanos

    class R:
        brands = [{"id": i, "name": f"B{i}", "match_score": 80, "has_email_contact": i % 2 == 0} for i in range(40)]

    monkeypatch.setattr(thanos, "rank", lambda *a, **k: R())
    out = op.first_brands(None, 1, n=4)
    assert [b["id"] for b in out["brands"]] == [0, 1, 2, 3]
    assert out["pipeline"] == {"sourced": 40, "emails_found": 20, "pitches_week": 20, "follow_ups": 20}

    R.brands = [{"id": i, "has_email_contact": True} for i in range(40)]
    assert op.first_brands(None, 1, n=3)["pipeline"]["pitches_week"] == op.FIRST_WEEK_SENDS
