"""Asking Polly for a person gets the team's address, not a pitch check-in."""
import unittest

from services.polly_support import TEAM_EMAIL, team_reply, wants_team


class WantsTeamTests(unittest.TestCase):
    def test_requests_for_a_person(self):
        for text in ("email the team", "Email the Newcollab team please", "can I talk to a human?",
                     "I want to speak to a real person", "contact support", "support", "what's the support email",
                     "how do I contact you", "get in touch with someone at newcollab", "message the founder"):
            self.assertTrue(wants_team(text), text)

    def test_normal_polly_turns(self):
        for text in ("email the brand again", "write an email to Speedo's PR team", "contact a brand for me",
                     "find brands to contact", "talk me through my pitch", "help me reply to Anua", "",
                     "who should I email next?"):
            self.assertFalse(wants_team(text), text)

    def test_reply(self):
        self.assertIn(TEAM_EMAIL, team_reply("Maya"))
        self.assertTrue(team_reply("Maya").startswith("Sure, Maya."))
        self.assertTrue(team_reply("").startswith("Sure. "))


if __name__ == "__main__":
    unittest.main()
