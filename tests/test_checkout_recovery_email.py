"""The three emails after a Pro checkout that didn't go through: short, the creator's own brands, real data only."""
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
        self.assertEqual(m["subject"], "Last reminder: your pitches to Forme.Science and Anua")  # no "(US)"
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
        self.assertEqual(m["subject"], "Last reminder: still want Polly sending your pitches?")
        self.assertIn("This is the last reminder.", m["html"])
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


class SequenceTests(unittest.TestCase):
    def test_first_email_resumes_checkout(self):
        m = CR.recovery_email("Maya", "https://checkout.stripe.com/r/abc", "https://u", BRANDS)
        self.assertEqual(m["subject"], "Your checkout didn't finish")
        for text in ("You're one step from your first pitch", "Maya, your Pro checkout didn't go through, so you "
                     "weren't charged.", "Forme.Science", "Finish checkout", "https://checkout.stripe.com/r/abc",
                     "Card declined?"):
            self.assertIn(text, m["html"])
        self.assertNotIn("Rhode", m["html"])
        import re
        text = re.sub(r"<[^>]+>", " ", m["html"]).lower()
        for word in ("discount", "% off", "coupon", "promo"):  # no discount anywhere
            self.assertNotIn(word, text)

    def test_proof_uses_the_strongest_real_fact(self):
        facts = {"replied": "Anua", "viewed": "Anua", "pros_week": 18, "pitches_week": 1317}
        m = CR.proof_email("Maya", "https://app/pro", "", BRANDS, facts)
        self.assertEqual(m["subject"], "Anua looked at your portfolio")  # replies are never the hook
        self.assertNotIn("replied", m["html"])
        self.assertIn("18 creators started their assistant this week. Polly sent 1,317 pitches for them.", m["html"])
        m = CR.proof_email("", "https://app/pro", "", BRANDS, {"viewed": "Rhode", "pros_week": 2, "pitches_week": 40})
        self.assertEqual(m["subject"], "Rhode looked at your portfolio")
        self.assertNotIn("creators started", m["html"])  # small numbers are not shown
        m = CR.proof_email("", "https://app/pro", "", [], {"pros_week": 18, "pitches_week": 1317})
        self.assertEqual(m["subject"], "18 creators started their assistant this week")
        m = CR.proof_email("", "https://app/pro", "", [], {})
        self.assertEqual(m["subject"], "Your pitches are still waiting")

    def test_last_reminder_says_how_live_the_brand_is(self):
        from datetime import datetime, timedelta, timezone
        two_days = (datetime.now(timezone.utc) - timedelta(days=2, hours=1)).isoformat()
        cards = [{**BRANDS[0], "posts": [{"posted_at": two_days}]}, BRANDS[1]]
        html = CR.second_email("Maya", "https://x", "", cards)["html"]
        self.assertIn("Forme.Science worked with a creator 2 days ago. Brands answer fastest while a campaign is "
                      "live. This is the last reminder.", html)


class FakeCursor:
    def __init__(self, rows):
        self.rows, self.sql = rows, []

    def execute(self, sql, params=None):
        self.sql.append((sql, params))

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return None


class FakeConn:
    def __init__(self, rows):
        self.cur = FakeCursor(rows)

    def cursor(self, cursor_factory=None):
        return self.cur

    def rollback(self):
        pass


class ProofCronTests(unittest.TestCase):
    def test_sends_once_with_real_facts(self):
        from unittest import mock
        conn = FakeConn([{"creator_id": 7, "first_sent": None}])
        sent = []
        who = {"first": "Maya", "email": "m@x.co", "is_pro": False, "user_id": 3}
        with mock.patch("services.polly_alerts.ensure_alert_tables"), \
                mock.patch("services.polly_alerts._recipient", return_value=who), \
                mock.patch("services.polly_alerts._unsubscribe_url", return_value="https://u"), \
                mock.patch("services.polly_alerts._log_email") as log:
            out = CR.email_proof_recovery(
                conn, send_fn=lambda *a: sent.append(a) or {"success": True},
                matches_fn=lambda c, i, size=12: {"brands": BRANDS},
                proof_fn=lambda c, i: {"viewed": "Anua"})
        self.assertEqual(out[0]["subject"], "Anua looked at your portfolio")
        self.assertEqual(sent[0][4], "checkout_recovery_proof")
        self.assertIn("utm_campaign=checkout_recovery_proof", sent[0][2])
        log.assert_called_once()
        sql, params = conn.cur.sql[0]
        self.assertIn("checkout_recovery_2", params)  # never after the last reminder


if __name__ == "__main__":
    unittest.main()
