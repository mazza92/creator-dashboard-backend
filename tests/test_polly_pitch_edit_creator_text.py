import unittest
from unittest import mock

from services import polly_pitch_edit as pe

CARD = {"brand_name": "Aquaphor", "subject": "UGC idea for Aquaphor",
        "body": "Hi Aquaphor team,\n\nI have an idea for Healing Ointment.\n\nMireille", "version": 1}
PASTED = ("Hi Aquaphor team, My name is Mireille Schiamberg and I am Public Relations chair for Aephi at Indiana "
          "University. We are currently planning our upcoming Spring Recruitment and would love your support.")


class CreatorText(unittest.TestCase):
    """Dec 2026: a creator pasted her intro, then said "add what I sent above"; the edit never saw her text."""

    def test_finds_pasted_text(self):
        self.assertEqual(pe.creator_text_for("so good but add what i sent above", ["yes", PASTED]), PASTED)
        self.assertEqual(pe.creator_text_for(PASTED, []), PASTED)
        self.assertEqual(pe.creator_text_for("make it shorter", [PASTED]), "")

    def test_text_goes_in_word_for_word_and_original_is_kept(self):
        new_body = "Hi Aquaphor team,\n\n" + PASTED.split(",", 1)[1].strip() + "\n\nMireille"
        with mock.patch.object(pe, "_llm_edit", return_value={"subject": CARD["subject"], "body": new_body,
                                                              "changed": True}) as llm:
            out = pe.revise_pitch(dict(CARD), "add what i sent above", creator_text=PASTED)
        self.assertTrue(out["changed"])
        self.assertIn("word for word", llm.call_args.args[1])
        self.assertEqual(out["pitch"]["original"]["body"], CARD["body"])

    def test_edit_that_drops_their_text_is_refused(self):
        with mock.patch.object(pe, "_llm_edit", return_value={"subject": CARD["subject"], "changed": True,
                                                              "body": "Hi Aquaphor team,\n\nLove your brand!\n\nMireille"}):
            out = pe.revise_pitch(dict(CARD), "add what i sent above", creator_text=PASTED)
        self.assertFalse(out["changed"])
        self.assertIn("couldn't fit your text", out["why_not"])

    def test_go_back_to_original(self):
        edited = {**CARD, "body": "Hi Aquaphor team,\n\nSomething else.\n\nMireille", "version": 3,
                  "original": {"subject": CARD["subject"], "body": CARD["body"]}}
        out = pe.revise_pitch(edited, "go back to orignial")
        self.assertTrue(out["changed"])
        self.assertEqual(out["pitch"]["body"], CARD["body"])
        self.assertEqual(out["pitch"]["version"], 4)
        self.assertFalse(pe.revise_pitch(dict(CARD), "go back to the original")["changed"])


if __name__ == "__main__":
    unittest.main()
