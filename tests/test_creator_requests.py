"""Brand -> creator requests from the portfolio's "Get in touch": send first, account as a side effect."""

import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import psycopg2

from services import creator_requests as cr

SCHEMA = "creator_requests_t"
DDL = f"""
DROP SCHEMA IF EXISTS {SCHEMA} CASCADE;
CREATE SCHEMA {SCHEMA};
SET search_path TO {SCHEMA};
CREATE TABLE users (id SERIAL PRIMARY KEY, first_name TEXT, last_name TEXT, email TEXT UNIQUE, phone TEXT,
                    country TEXT, password TEXT NOT NULL, role TEXT, is_verified BOOLEAN, last_login TIMESTAMPTZ);
CREATE TABLE creators (id SERIAL PRIMARY KEY, username TEXT, user_id INTEGER, kit_slug TEXT, niche TEXT,
                       approval_status TEXT);
CREATE TABLE brands (id SERIAL PRIMARY KEY, name TEXT NOT NULL, description TEXT, category TEXT, website TEXT, logo TEXT,
                     user_id INTEGER);
"""


def _conn():
    return psycopg2.connect(host=os.getenv("DB_HOST"), port=os.getenv("DB_PORT"), dbname=os.getenv("DB_NAME"),
                            user=os.getenv("DB_USER"), password=os.getenv("DB_PASSWORD") or None,
                            options=f"-c search_path={SCHEMA}")


class CreatorRequestTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            boot = psycopg2.connect(host=os.getenv("DB_HOST"), port=os.getenv("DB_PORT"),
                                    dbname=os.getenv("DB_NAME"), user=os.getenv("DB_USER"),
                                    password=os.getenv("DB_PASSWORD") or None)
        except Exception as err:
            raise unittest.SkipTest(f"no db: {err}")
        boot.autocommit = True
        boot.cursor().execute(DDL)
        boot.close()

    @classmethod
    def tearDownClass(cls):
        try:
            c = _conn()
            c.autocommit = True
            c.cursor().execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
            c.close()
        except Exception:
            pass

    def setUp(self):
        self.conn = _conn()
        cur = self.conn.cursor()
        cur.execute("""DROP TABLE IF EXISTS creator_requests;
                       TRUNCATE users, creators, brands RESTART IDENTITY;
                       INSERT INTO users (first_name, email, password, role) VALUES
                         ('Alyssa', 'alyssa@gmail.com', 'x', 'creator'), ('Ana', 'ana@gmail.com', 'x', 'creator');
                       INSERT INTO creators (username, user_id, niche, approval_status) VALUES
                         ('alyssanicolee__', 1, 'skincare', 'approved'), ('ana', 2, 'skincare', 'approved');""")
        self.conn.commit()
        self.mail = mock.Mock()
        self.note = mock.patch("services.polly_autopilot.post_thread_note").start()
        self.addCleanup(mock.patch.stopall)

    def tearDown(self):
        self.conn.close()

    def _create(self, **kw):
        args = {"username": "alyssanicolee__", "email": "sarah@glossier.com", "collab_type": "gifted",
                "note": "", "mailer": self.mail}
        args.update(kw)
        return cr.create(self.conn, **args)

    def test_email_sender_gets_a_confirm_link_first_and_the_creator_nothing_yet(self):
        out = self._create()
        self.assertEqual(out["status"], "awaiting_confirm")
        self.assertTrue(out["new_account"])
        to, subject, html = self.mail.call_args.args
        self.assertEqual(to, "sarah@glossier.com")
        self.assertIn("Confirm your request to Alyssa", subject)
        self.assertIn(f"https://app.newcollab.co/for-brands/confirm?token={out['token']}", html)
        cur = self.conn.cursor()
        cur.execute("SELECT website, name FROM brands WHERE id = %s", (out["brand_id"],))
        self.assertEqual(cur.fetchone()[0], "https://glossier.com")
        self.note.assert_not_called()

    def test_confirm_delivers_once_with_reply_to_the_brand_and_signs_in(self):
        out = self._create(note="Hi Alyssa, a box of our new serum?")
        self.mail.reset_mock()
        who = cr.confirm(self.conn, out["token"], mailer=self.mail)
        self.assertEqual((who["user_id"], who["brand_id"]), (out["user_id"], out["brand_id"]))
        to, subject, html = self.mail.call_args.args
        self.assertEqual(to, "alyssa@gmail.com")
        self.assertEqual(self.mail.call_args.kwargs["reply_to"], "sarah@glossier.com")
        self.assertIn("a box of our new serum", html)
        self.note.assert_called_once()
        self.mail.reset_mock()
        cr.confirm(self.conn, out["token"], mailer=self.mail)  # second click: signs in, never re-sends
        self.mail.assert_not_called()

    def test_google_sender_is_delivered_at_once(self):
        out = self._create(verified_by="google")
        self.assertEqual(out["status"], "sent")
        self.assertEqual(self.mail.call_args.args[0], "alyssa@gmail.com")

    def test_personal_email_creator_email_and_unknown_creator_are_refused(self):
        with self.assertRaises(cr.RequestError) as e:
            self._create(email="sarah@gmail.com")
        self.assertEqual(e.exception.code, "NOT_A_BRAND")
        with self.assertRaises(cr.RequestError) as e:
            self._create(email="sarah@gmail.com", verified_by="google")
        self.assertEqual(e.exception.code, "NOT_A_BRAND")
        self.assertIn("Google Workspace", str(e.exception))
        self.conn.cursor().execute("UPDATE users SET email = 'ana@anastudio.com' WHERE id = 2")
        self.conn.commit()
        with self.assertRaises(cr.RequestError) as e:
            self._create(email="ana@anastudio.com")
        self.assertEqual(e.exception.code, "CREATOR_ACCOUNT")
        with self.assertRaises(cr.RequestError) as e:
            self._create(username="nobody")
        self.assertEqual(e.exception.status, 404)

    def test_an_existing_brand_reuses_its_account(self):
        first = self._create()
        second = self._create(username="ana")
        self.assertFalse(second["new_account"])
        self.assertEqual(first["brand_id"], second["brand_id"])

    def test_rate_limit_and_expired_links(self):
        for _ in range(cr.PER_EMAIL_PER_DAY):
            out = self._create()
        with self.assertRaises(cr.RequestError) as e:
            self._create()
        self.assertEqual(e.exception.status, 429)
        later = datetime.now(timezone.utc) + cr.TOKEN_TTL + timedelta(hours=1)
        with self.assertRaises(cr.RequestError) as e:
            cr.confirm(self.conn, out["token"], mailer=self.mail, now=later)
        self.assertEqual(e.exception.code, "EXPIRED")

    def test_default_note_and_similar_count(self):
        out = self._create(collab_type="paid")
        cur = self.conn.cursor()
        cur.execute("SELECT note, collab_type FROM creator_requests WHERE id = %s", (out["id"],))
        note, kind = cur.fetchone()
        self.assertEqual(kind, "paid")
        self.assertTrue(note.startswith("Hi Alyssa, we're looking for 2-3 UGC videos"))
        self.assertEqual(cr.similar_count(self.conn, 1), 1)

    def test_delivered_requests_show_in_the_brand_list_and_the_creator_bell(self):
        out = self._create(note="Hi Alyssa, a box of our serum?")
        self.assertEqual(cr.for_brand(self.conn, out["brand_id"]), [])  # not confirmed yet
        cr.confirm(self.conn, out["token"], mailer=self.mail)
        rows = cr.for_brand(self.conn, out["brand_id"])
        self.assertEqual([(r["username"], r["status"]) for r in rows], [("alyssanicolee__", "sent")])
        since = datetime.now(timezone.utc) - timedelta(days=1)
        bell = cr.for_creator(self.conn, 1, since)
        self.assertEqual(len(bell), 1)
        href = cr.reply_href(bell[0], "Glossier")
        self.assertTrue(href.startswith("mailto:sarah@glossier.com?subject=Re%3A%20your%20product"))


if __name__ == "__main__":
    unittest.main()


class FounderAlertTests(unittest.TestCase):
    """Dec 18 2026: brand requests went unnoticed; the founder gets one email per request (and one on delivery)."""

    REQ = {"id": 9, "brand_name": "Sutrastyle", "brand_website": "https://sutrastyle.com", "email": "ana@sutrastyle.com",
           "creator_first_name": "Umairat", "creator_username": "umairat", "creator_id": 5276, "collab_type": "paid",
           "status": "awaiting_confirm", "note": "Could we share our brief?"}

    def test_new_request_awaiting_confirmation(self):
        from datetime import datetime
        from services.creator_requests import founder_alert_email
        subject, html = founder_alert_email({**self.REQ, "created_at": datetime(2026, 12, 9, 15, 28)}, "new", True)
        self.assertEqual(subject, "New brand request: Sutrastyle -> Umairat (paid UGC), awaiting confirmation")
        for text in ("ana@sutrastyle.com", "New brand account", "@umairat", "Dec 09, 15:28 UTC",
                     "hasn&#x27;t received it yet", "https://newcollab.co/kit/umairat"):
            self.assertIn(text, html)

    def test_delivered_and_confirmed_subjects(self):
        from services.creator_requests import founder_alert_email
        self.assertEqual(founder_alert_email({**self.REQ, "status": "sent", "collab_type": "gifted"}, "new")[0],
                         "New brand request: Sutrastyle -> Umairat (gifted product)")
        self.assertEqual(founder_alert_email(self.REQ, "confirmed")[0],
                         "Brand request delivered: Sutrastyle -> Umairat")

    def test_never_raises(self):
        from unittest import mock
        from services.creator_requests import founder_alert
        conn = mock.MagicMock()
        conn.cursor.side_effect = RuntimeError("db down")
        founder_alert(conn, 1, "new")  # no exception
