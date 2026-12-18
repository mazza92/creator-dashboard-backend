"""Atlas Hunter budget: monthly pacing, creator sends first (services.atlas.budget)."""
import unittest
from datetime import date, datetime, timezone
from unittest import mock

from services.atlas import budget as B

NOW = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)


class UsageConn:
    """hunter_usage rows for today: {kind: calls}."""

    def __init__(self, rows):
        self.rows = rows

    def cursor(self, *a, **k):
        conn = self

        class Cur:
            def execute(self, sql, params=None):
                self.out = list(conn.rows.items())

            def fetchall(self):
                return self.out
        return Cur()


def acct(remaining, reset=date(2026, 12, 30)):
    return {"remaining": remaining, "reset": reset, "source": "hunter"}


class BudgetTests(unittest.TestCase):
    def test_allowance_paces_the_month(self):
        p = B.plan(UsageConn({}), now=NOW, acct=acct(1000))
        self.assertEqual((p["days_left"], p["allowance"]), (20, 50.0))

    def test_sends_come_first_others_get_spare_and_a_share(self):
        a = acct(1000)
        # 60 verifications for sends today = 30 credits (allowance 50 incl. today's spend: (1000+30)/20 = 51.5)
        conn = UsageConn({"verify@send": 60})
        self.assertTrue(B.allowed(conn, "verify", B.SEND, now=NOW, acct=a))
        self.assertTrue(B.allowed(conn, "domain_search", B.PUBLISH, now=NOW, acct=a))   # 1 credit, share 7.7
        busy = UsageConn({"verify@send": 90})                                             # 45 credits: 85% passed
        self.assertTrue(B.allowed(busy, "verify", B.SEND, now=NOW, acct=a))
        self.assertFalse(B.allowed(busy, "domain_search", B.PUBLISH, now=NOW, acct=a))
        self.assertFalse(B.allowed(busy, "domain_search", B.REPLACE, now=NOW, acct=a))

    def test_publish_share_caps_enrichment(self):
        a = acct(1000)
        conn = UsageConn({"domain_search@publish": 16})                                   # 16 of ~15.8 share
        self.assertFalse(B.allowed(conn, "domain_search", B.PUBLISH, now=NOW, acct=a))
        self.assertTrue(B.allowed(conn, "domain_search", B.REPLACE, now=NOW, acct=a))

    def test_send_stops_at_its_ceiling_and_at_zero_credits(self):
        a = acct(1000)
        self.assertFalse(B.allowed(UsageConn({"verify@send": 170}), "verify", B.SEND, now=NOW, acct=a))
        self.assertFalse(B.allowed(UsageConn({}), "verify", B.SEND, now=NOW, acct=acct(0)))

    def test_old_rows_without_purpose_count_as_sends(self):
        p = B.plan(UsageConn({"verify": 10, "domain_search": 2}), now=NOW, acct=acct(1000))
        self.assertEqual(p["spent_today"], {"total": 7.0, "send": 7.0})

    def test_purpose_tags_usage_rows(self):
        self.assertEqual(B.usage_kind("verify"), "verify@send")
        with B.purpose(B.PUBLISH):
            self.assertEqual(B.usage_kind("domain_search"), "domain_search@publish")
        self.assertEqual(B.current_purpose(), B.SEND)

    def test_hunter_account_numbers(self):
        out = B.account(now=NOW, fetch=lambda: {"credits": {"used": 1500, "available": 2000},
                                                 "reset_date": "2027-01-03"})
        self.assertEqual((out["remaining"], out["reset"], out["source"]), (500.0, date(2027, 1, 3), "hunter"))

    def test_estimate_without_account(self):
        with mock.patch.dict("os.environ", {"HUNTER_MONTHLY_CREDITS": "2000", "HUNTER_RESET_DAY": "3"}):
            out = B.account(now=NOW, fetch=lambda: {})
            self.assertEqual((out["remaining"], out["reset"]), (None, date(2027, 1, 3)))
            p = B.plan(UsageConn({"verify@send": 200}), now=NOW, acct=out)
            self.assertEqual(p["source"], "estimate")
            self.assertEqual(p["remaining"], 1900.0)

    def test_spend_respects_the_budget(self):
        from services import contact_repair as cr
        conn = mock.MagicMock()
        with mock.patch.dict("os.environ", {"HUNTER_API_KEY": "k"}), \
                mock.patch.object(cr, "_calls_today", return_value=0), \
                mock.patch.object(B, "allowed", return_value=False):
            self.assertFalse(cr._spend(conn, "verify"))
        with mock.patch.dict("os.environ", {"HUNTER_API_KEY": "k"}), \
                mock.patch.object(cr, "_calls_today", return_value=0), \
                mock.patch.object(B, "allowed", return_value=True):
            with B.purpose(B.REPLACE):
                self.assertTrue(cr._spend(conn, "domain_search"))
        self.assertIn("domain_search@replace", str(conn.cursor.return_value.execute.call_args))
