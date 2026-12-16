"""Dec 2026: {{first_name}} after a greeting addresses the brand, not the creator."""
import unittest

from services.polly_pitch_edit import fill_template

T = "Hi {{first_name}},\n\nI'm Diksha, I love {{brand}}.\n\nBest,\n{{first_name}}"


class TemplateGreeting(unittest.TestCase):
    def test_greeting_names_the_brand_and_sign_off_keeps_the_creator(self):
        out = fill_template(T, {"brand": "Acure", "first_name": "Diksha"})
        self.assertTrue(out.startswith("Hi Acure team,"))
        self.assertTrue(out.endswith("Best,\nDiksha"))
        self.assertIn("I love Acure.", out)

    def test_contact_name_used_when_known(self):
        out = fill_template("Hello {{name}}!\nx", {"brand": "Acure", "first_name": "Diksha",
                                                   "contact_first_name": "Maya"})
        self.assertTrue(out.startswith("Hello Maya!"))

    def test_no_greeting_unchanged(self):
        self.assertEqual(fill_template("I'm {{first_name}}", {"first_name": "Diksha", "brand": "X"}), "I'm Diksha")
