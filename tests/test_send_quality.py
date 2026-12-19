"""Dec 2026 send audit: real broken Autopilot pitches must be held or fixed, good ones pass untouched."""
import unittest

from services.send_quality import check, explain
from services.gig_autopilot import _clean_title, compose

GOOD = ("Hi QVR Hair team,\n\nA cozy wash-day routine video with your Afro Kinky Bulk Hair Extensions.\n\n"
        "No fee. Just product + shipping to Leesburg, United States.\n\nWould love to make this for you.\nFaith")


class SendQuality(unittest.TestCase):
    def test_a_good_pitch_passes_untouched(self):
        out = check({"brand_name": "QVR Hair", "to_email": "influencer01d@qvr.com",
                     "subject": "Video idea for Afro Kinky Bulk Hair Extensions", "body": GOOD},
                    creator_first="Faith", other_brands=["Beauty Works", "Sol de Janeiro"])
        self.assertEqual((out["holds"], out["fixes"]), ([], []))

    def test_greeting_the_creator_by_her_own_name_is_held(self):
        out = check({"brand_name": "Kit & Kin", "to_email": "press@kitandkin.com", "subject": "Hi",
                     "body": "Hi Diksha,\n\nI'm Diksha Saini, a beauty creator."}, creator_first="Diksha")
        self.assertEqual(out["holds"], ["greets_creator:Diksha"])
        self.assertIn("your own name", explain(out["holds"]))

    def test_another_brands_name_is_held(self):
        out = check({"brand_name": "Solawave", "to_email": "partnerships@solawave.co", "subject": "x",
                     "body": "Hi Poppy & Peonies team,\n\nI'd love to feature your bag."}, creator_first="Olesia")
        self.assertEqual(out["holds"], ["greets_other_brand:Poppy & Peonies team"])
        out = check({"brand_name": "ADEAM", "to_email": "press@adeamonline.com", "subject": "x",
                     "body": "Hi ADEAM,\n\nI'm a big fan of Everlane and would love to collaborate."},
                    creator_first="Vicky", other_brands=["Everlane", "Laura Lombardi"])
        self.assertIn("names_other_brand:Everlane", out["holds"])

    def test_unfilled_template_slots_are_held(self):
        out = check({"brand_name": "ADEAM", "to_email": "press@adeamonline.com", "subject": "x",
                     "body": "Hi ADEAM,\n\nI share lifestyle content on Instagram ({{followers}} followers)."})
        self.assertTrue(out["holds"][0].startswith("placeholder:"))
        self.assertTrue(check({"brand_name": "A", "to_email": "a@a.com", "subject": "x",
                               "body": "Hi A team,\n\nShipping to [CITY, COUNTRY]."})["holds"])

    def test_inboxes_brands_dont_read_are_held(self):
        for inbox in ("accessibility@revolve.com", "orders@baebrow.com", "noreply@x.com", "privacy@x.com"):
            self.assertTrue(check({"brand_name": "Revolve", "to_email": inbox, "subject": "x", "body": GOOD})["holds"])
        for inbox in ("hello@x.com", "pr@x.com", "support@x.com", "erica.wenham@nipandfab.com"):
            self.assertFalse(check({"brand_name": "QVR Hair", "to_email": inbox, "subject": "x", "body": GOOD})["holds"])

    def test_paid_subject_without_a_rate_is_fixed_not_held(self):
        out = check({"brand_name": "EF Skin", "to_email": "shop@efskin.com", "subject": "Paid UGC — 1 post + 2 raw files",
                     "body": "Hi EF Skin team!\n\nI'd love to collaborate.\n\nBest,\nMaia", "product": "Glow Serum"})
        self.assertEqual((out["holds"], out["fixes"], out["subject"]), ([], ["paid_subject_without_rate"], "Video idea for Glow Serum"))
        paid = check({"brand_name": "EF Skin", "to_email": "shop@efskin.com", "subject": "Paid UGC — 1 post + 2 raw files",
                      "body": "Hi EF Skin team,\n\nRate: $100 for 1 organic post + 2 UGC files.\n\nMaia"})
        self.assertEqual(paid["fixes"], [])

    def test_a_contact_persons_first_name_is_fine(self):
        out = check({"brand_name": "Nip + Fab", "to_email": "erica.wenham@nipandfab.com", "subject": "x",
                     "body": "Hi Erica,\n\nAn idea for Nip + Fab."}, creator_first="Maia")
        self.assertEqual(out["holds"], [])


class GigTitles(unittest.TestCase):
    def test_junk_brief_titles_are_dropped(self):
        self.assertEqual(_clean_title("$350"), "")
        self.assertEqual(_clean_title("Creator"), "")
        self.assertEqual(_clean_title("Whipp Creator Campaign (FB"), "Whipp Creator Campaign")
        self.assertEqual(_clean_title("Couples Fitness App: $600"), "Couples Fitness App")
        self.assertEqual(_clean_title("Forchics Eyelash Serum"), "Forchics Eyelash Serum")

    def test_compose_never_says_brief_for_a_price(self):
        mail = compose({"brand_name": "JamYak", "product_name": "$350"}, {"first_name": "Wes", "niches": ["tech"]})
        self.assertIn("I saw your paid UGC brief for JamYak and", mail["body"])
        self.assertEqual(mail["subject"], "Your paid UGC brief: JamYak")


if __name__ == "__main__":
    unittest.main()


def test_fix_greeting_rewrites_other_brand_and_own_name_only():
    from services.send_quality import fix_greeting
    assert fix_greeting("Hi Chomps Team,\n\nHope you are well.", "etee") == "Hi etee team,\n\nHope you are well."
    assert fix_greeting("Hey Jill,\nIdea", "fLASH Cosmetics", "Jill") == "Hey fLASH Cosmetics team,\nIdea"
    for body in ("Hi etee team,\nx", "Hi there,\nx", "Hi Sarah,\nx", "Hello Team,\nx", "No greeting here"):
        assert fix_greeting(body, "etee", "Jill") == body
    assert fix_greeting("Hi Glow team,\nx", "Glow Recipe (US)") == "Hi Glow team,\nx"


def test_plain_hi_team_is_not_a_wrong_brand():
    from services.send_quality import check
    item = {"brand_name": "etee", "body": "Hi Team,\nx", "subject": "x", "to_email": "a@etee.com"}
    assert check(item)["holds"] == []
