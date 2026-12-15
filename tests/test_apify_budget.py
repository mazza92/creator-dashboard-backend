"""Dec 15 2026: every Apify start shares one daily budget, logged in apify_spend."""
import unittest
from unittest import mock

from services import radar_source as src


class _Ledger:
    def __init__(self, spent):
        self.spent, self.rows, self.closed = spent, [], False

    def cursor(self):
        led = self

        class C:
            def execute(self, sql, args=None):
                if sql.startswith("INSERT"):
                    led.rows.append(args)

            def fetchone(self):
                return (led.spent,)
        return C()

    def close(self):
        self.closed = True


class TestApifyBudget(unittest.TestCase):
    def _post(self):
        resp = mock.MagicMock(status_code=201)
        resp.json.return_value = {"data": {"id": "run1"}}
        return resp

    def test_start_logs_spend(self):
        led = _Ledger(0.5)
        with mock.patch.object(src, "_ledger", return_value=led), mock.patch.object(src, "_headers", return_value={}), \
                mock.patch.object(src.requests, "post", return_value=self._post()) as post:
            self.assertEqual(src.start_posts_run(["u1", "u2"]), "run1")
        post.assert_called_once()
        self.assertEqual(led.rows[0][:3], ("posts", 2, round(src.estimate_cost(2), 4)))
        self.assertTrue(led.closed)

    def test_over_budget_refuses_without_calling_apify(self):
        led = _Ledger(2.99)
        with mock.patch.dict("os.environ", {"APIFY_DAILY_USD": "3"}), mock.patch.object(src, "_ledger", return_value=led), \
                mock.patch.object(src.requests, "post") as post:
            with self.assertRaises(src.SourceUnavailable):
                src.start_run(["gifted"], ["pr package"], 12)
        post.assert_not_called()
        self.assertEqual(led.rows, [])

    def test_media_costs_more_than_posts(self):
        led = _Ledger(0)
        with mock.patch.object(src, "_ledger", return_value=led), mock.patch.object(src, "_headers", return_value={}), \
                mock.patch.object(src.requests, "post", return_value=self._post()):
            src.start_media_run(["u1"])
        self.assertGreater(float(led.rows[0][2]), src.estimate_cost(1))

    def test_no_ledger_still_starts(self):
        with mock.patch.object(src, "_ledger", return_value=None), mock.patch.object(src, "_headers", return_value={}), \
                mock.patch.object(src.requests, "post", return_value=self._post()):
            self.assertEqual(src.start_run([], ["q"], 5), "run1")


if __name__ == "__main__":
    unittest.main()
