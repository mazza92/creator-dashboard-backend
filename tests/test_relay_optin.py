import unittest
from unittest import mock

from services import autopilot_health as ah
from services import pitch_relay as pr

ENV = {"JWT_SECRET_KEY": "k", "PITCH_RELAY_DOMAIN": "send.newcollab.co", "RESEND_API_KEY": "re_x"}


class TestOptinToken(unittest.TestCase):
    """Dec 2026: an email button switches a creator to Send without Gmail in one tap (signed, no login)."""

    def test_round_trip_and_tamper(self):
        with mock.patch.dict("os.environ", ENV):
            t = pr.optin_token(5084, now=1000)
            self.assertEqual(pr.read_optin_token(t, now=2000), 5084)
            self.assertIsNone(pr.read_optin_token(t.replace("5084", "5085", 1), now=2000))
            self.assertIsNone(pr.read_optin_token(t, now=1000 + pr.OPTIN_TTL_SECONDS + 1))
            self.assertIsNone(pr.read_optin_token("garbage", now=2000))

    def test_gmail_address(self):
        self.assertTrue(pr.is_gmail_address("Me@Gmail.com"))
        self.assertTrue(pr.is_gmail_address("x@googlemail.com"))
        self.assertFalse(pr.is_gmail_address("tiffany@icloud.com"))
        self.assertFalse(pr.is_gmail_address(None))


class TestRelayFirstEmail(unittest.TestCase):
    def _gmail_email(self, **facts):
        with mock.patch.dict("os.environ", ENV), mock.patch("services.polly_alerts.render_email",
                                                            side_effect=lambda f, s, lines, buttons, u: {
                                                                "lines": lines, "buttons": buttons}):
            out = ah.gmail_email("Tiffany", {"creator_id": 5084, "waiting": 1, **facts})
        return out

    def test_icloud_creator_gets_the_relay_first(self):
        out = self._gmail_email(account_email="tiffany@icloud.com")
        self.assertEqual(out["subject"], "One tap and your pitches start going out")
        first = out["html"]["buttons"][0]
        self.assertEqual(first["label"], "Start sending my pitches")
        self.assertIn("/api/polly/autopilot/relay-optin?t=5084.", first["href"])
        self.assertIn("tiffany@icloud.com", " ".join(out["html"]["lines"]))

    def test_gmail_creator_keeps_connect_first_with_one_tap_alternative(self):
        out = self._gmail_email(account_email="tiff@gmail.com")
        labels = [b["label"] for b in out["html"]["buttons"]]
        self.assertEqual(labels, ["Connect Gmail", "Send without Gmail"])
        self.assertIn("relay-optin", out["html"]["buttons"][1]["href"])

    def test_revoked_gmail_is_a_reconnect_not_the_relay(self):
        out = self._gmail_email(account_email="tiffany@icloud.com", revoked=True)
        self.assertEqual(out["subject"], "Your Gmail disconnected, so your pitches are on hold")

    def test_chat_note_for_icloud(self):
        with mock.patch.dict("os.environ", ENV):
            note = ah.chat_note(ah.GMAIL_KIND, {"account_email": "tiffany@icloud.com", "waiting": 1})
        self.assertIn("isn't a Gmail inbox", note["text"])
        self.assertEqual(note["chips"][0]["label"], "Send without Gmail")


class TestOffer(unittest.TestCase):
    def test_offer_dry_run_and_test_email_do_not_log(self):
        rows = [{"creator_id": 1, "account_email": "a@icloud.com", "waiting": 2},
                {"creator_id": 2, "account_email": "b@gmail.com", "waiting": 0}]
        who = lambda conn, cid: {"user_id": cid, "email": f"u{cid}@x.co", "first": "A"}
        sent = []
        with mock.patch.dict("os.environ", ENV), \
                mock.patch.object(ah, "offer_candidates", return_value=rows), \
                mock.patch("services.polly_alerts._recipient", side_effect=who), \
                mock.patch("services.polly_alerts.ensure_alert_tables"), \
                mock.patch("services.polly_alerts._unsubscribe_url", return_value=""), \
                mock.patch("services.polly_alerts._log_email") as log:
            dry = ah.send_relay_offer(mock.MagicMock(), dry_run=True)
            test = ah.send_relay_offer(mock.MagicMock(), dry_run=False, test_email="team@newcollab.co",
                                       send_fn=lambda to, s, h, u, k: sent.append((to, s, k)) or {"success": True})
        self.assertEqual([i["gmail_address"] for i in dry], [False, True])
        self.assertEqual(dry[0]["subject"], "One tap and your pitches start going out")
        self.assertEqual({t[0] for t in sent}, {"team@newcollab.co"})
        self.assertEqual({t[2] for t in sent}, {ah.OFFER_KIND})
        log.assert_not_called()


class TestOptinRoute(unittest.TestCase):
    def test_switches_and_redirects(self):
        from app import app
        conn = mock.MagicMock()
        with mock.patch.dict("os.environ", ENV), \
                mock.patch("pr_crm_routes.get_db_connection", return_value=conn), \
                mock.patch("routes.polly_autopilot.save_settings") as save, \
                mock.patch("routes.polly_autopilot._is_pro", return_value=True), \
                mock.patch("routes.polly_autopilot.set_enabled") as enabled, \
                mock.patch("routes.polly_autopilot.prioritize_fill"):
            token = pr.optin_token(5084)
            res = app.test_client().get(f"/api/polly/autopilot/relay-optin?t={token}")
            bad = app.test_client().get("/api/polly/autopilot/relay-optin?t=1.2.3")
        self.assertEqual(res.status_code, 302)
        self.assertIn("autopilot=relay_on", res.headers["Location"])
        save.assert_called_once_with(conn, 5084, {"send_via": "newcollab"})
        enabled.assert_called_once_with(conn, 5084, True)
        self.assertIn("autopilot=no_gmail", bad.headers["Location"])


if __name__ == "__main__":
    unittest.main()


class RelayOfferCron(unittest.TestCase):
    """Dec 15 2026: the one-tap offer goes out by itself, once, 24 hours after paying."""

    def test_candidates_wait_a_day_after_paying(self):
        cur = mock.MagicMock()
        cur.fetchall.return_value = []
        conn = mock.MagicMock()
        conn.cursor.return_value = cur
        ah.offer_candidates(conn)
        sql = cur.execute.call_args[0][0]
        self.assertIn("INTERVAL '24 hours'", sql)
        self.assertIn("NOT EXISTS", sql)

    def test_daily_alerts_run_it_and_policy_lets_it_through(self):
        import inspect
        from services import email_policy, polly_alerts
        self.assertIn("email_relay_offers", inspect.getsource(polly_alerts))
        self.assertIn("relay_offer", email_policy.TRANSACTIONAL)
        with mock.patch.object(ah, "send_relay_offer", return_value=[{"creator_id": 1}]) as run:
            self.assertEqual(ah.email_relay_offers(mock.MagicMock(), dry_run=True), [{"creator_id": 1}])
        self.assertTrue(run.call_args.kwargs["dry_run"])
