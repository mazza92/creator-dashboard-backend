import unittest
from unittest import mock

from services import brand_control as bc


class TestStatus(unittest.TestCase):
    def test_status_for(self):
        self.assertEqual(bc.status_for(1, 2, 6), bc.OK)
        self.assertEqual(bc.status_for(3, 2, 6), bc.WARN)
        self.assertEqual(bc.status_for(7, 2, 6), bc.DOWN)
        self.assertEqual(bc.status_for(None, 2, 6), bc.DOWN)


class TestAlerts(unittest.TestCase):
    def test_down_first_then_leads_ready_and_warnings(self):
        data = {"systems": [{"label": "Autopublish", "status": "warn", "detail": "late", "tab": "review"},
                            {"label": "Sources", "status": "down", "detail": "no brands in 2 days", "tab": "sources"}],
                "leads": [{"brand_id": 1}, {"brand_id": 2}],
                "publishing": {"decisions": [{"mode": "shadow", "would_publish": True, "n": 12},
                                             {"mode": "shadow", "would_publish": False, "n": 40},
                                             {"mode": "live", "would_publish": True, "n": 3}]}}
        out = bc.alerts(data)
        self.assertEqual([a["level"] for a in out], ["down", "warn", "info", "warn"])
        self.assertEqual(out[0]["text"], "Sources: no brands in 2 days")
        self.assertEqual(out[1]["text"], "2 brands said yes and wait on you")
        self.assertEqual(out[2]["text"], "12 curated brands ready to review")

    def test_quiet_day_has_no_alerts(self):
        self.assertEqual(bc.alerts({"systems": [{"label": "Atlas", "status": "ok", "detail": "x"}], "leads": [],
                                    "publishing": {"decisions": []}}), [])


class TestDecide(unittest.TestCase):
    def test_approve_publishes_and_overrides(self):
        conn = mock.MagicMock()
        with mock.patch("services.brand_quality_gate.set_override") as override, \
                mock.patch.object(bc, "_rescore") as rescore, \
                mock.patch.object(bc, "history", return_value={"brand": {"id": 5}}):
            out = bc.decide(conn, 5, "approve", note="looks good", by="me")
        override.assert_called_once_with(conn, 5, "approved", note="looks good", by="me")
        sql = conn.cursor.return_value.execute.call_args.args[0]
        self.assertIn("status = 'published'", sql)
        rescore.assert_called_once_with(conn, 5)
        self.assertEqual(out, {"brand": {"id": 5}})

    def test_reject_does_not_publish(self):
        conn = mock.MagicMock()
        with mock.patch("services.brand_quality_gate.set_override") as override, \
                mock.patch.object(bc, "_rescore"), mock.patch.object(bc, "history", return_value={}):
            bc.decide(conn, 5, "reject")
        self.assertEqual(override.call_args.args[2], "rejected")
        conn.cursor.return_value.execute.assert_not_called()

    def test_unknown_action(self):
        with self.assertRaises(ValueError):
            bc.decide(mock.MagicMock(), 5, "publish")


class TestRoutes(unittest.TestCase):
    def test_routes_are_admin_only(self):
        from app import app
        client = app.test_client()
        for path in ("/api/admin/brand-control/overview", "/api/admin/brand-control/review",
                     "/api/admin/brand-control/brand/1"):
            self.assertIn(client.get(path).status_code, (401, 403), path)
        self.assertIn(client.post("/api/admin/brand-control/brand/1/decide", json={"action": "approve"}).status_code,
                      (401, 403))


if __name__ == "__main__":
    unittest.main()


class TestBrandSearch(unittest.TestCase):
    def test_missing_of(self):
        full = {"logo_url": "https://img.logo.dev/a.com", "description": "x" * 50, "contact_email": "a@a.com",
                "category": "skincare"}
        self.assertEqual(bc.missing_of(full), [])
        self.assertEqual(bc.missing_of({**full, "logo_url": "https://www.google.com/s2/favicons?domain=a.com",
                                         "category": "general", "contact_email": " "}),
                         ["logo", "contact", "category"])

    def test_filters_paging_and_sort(self):
        conn = mock.MagicMock()
        cur = conn.cursor.return_value
        cur.fetchone.return_value = {"n": 120}
        cur.fetchall.return_value = [{"id": 1, "brand_name": "Glow", "logo_url": None, "description": "",
                                      "contact_email": "a@glow.co", "category": "skincare"}]
        out = bc.search_brands(conn, q="glow", status="draft", level="pitchable", missing="logo", sort="replies",
                               page=3, per=500)
        count_sql, count_params = cur.execute.call_args_list[0].args
        list_sql, list_params = cur.execute.call_args_list[1].args
        self.assertIn("b.status = %s", count_sql)
        self.assertIn("e.level = %s", count_sql)
        self.assertIn("google.com/s2/favicons", count_sql)
        self.assertEqual(count_params, ["%glow%"] * 3 + ["draft", "pitchable"])
        self.assertIn("COALESCE(p.replies, 0) DESC", list_sql)
        self.assertEqual(list_params[-2:], [100, 200])  # per capped at 100, page 3
        self.assertEqual((out["total"], out["items"][0]["missing"]), (120, ["logo", "description"]))

    def test_unknown_filters_are_ignored(self):
        conn = mock.MagicMock()
        cur = conn.cursor.return_value
        cur.fetchone.return_value = {"n": 0}
        cur.fetchall.return_value = []
        bc.search_brands(conn, status="nope", level="nope", missing="nope", sort="nope")
        sql, params = cur.execute.call_args_list[0].args
        self.assertEqual(params, [])
        self.assertIn("WHERE TRUE", sql)


class TestReviewQueue(unittest.TestCase):
    def test_brands_the_admin_decided_leave_the_ready_queue(self):
        from unittest.mock import MagicMock, patch
        from services import brand_control as bc

        sqls = []
        cur = MagicMock()
        cur.execute.side_effect = lambda sql, *a: sqls.append(sql)
        cur.fetchall.return_value = []
        conn = MagicMock()
        with patch.object(bc, "_cur", return_value=cur), patch.object(bc, "_has", return_value=True), \
                patch.object(bc, "_leads", return_value=[]):
            bc.review(conn)
        ready_sql = next(s for s in sqls if "atlas_publish_decisions" in s)
        self.assertIn("brand_quality_checks", ready_sql)
        self.assertIn("'rejected'", ready_sql)
