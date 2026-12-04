"""Dec 4 2026 churn audit fixes: false replies, gifted wins that never reached the Tracker, follow-ups that read as
spam."""
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from services import creator_tracker as ct
from services import polly_autopilot as pa
from services import polly_tools as pt
from services import polly_tracker as tr

NOW = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)


class OfferKind(unittest.TestCase):
    def test_gifted_and_paid_words(self):
        for text in ("Yess they are sending me goodies", "they're shipping me a PR box", "they gifted me products",
                     "XPN is sending me their products!"):
            self.assertEqual(pt.offer_kind(text), "gifted_offer", text)
        for text in ("they offered $400 for 2 videos", "paid collab!!", "they will pay 300 dollars"):
            self.assertEqual(pt.offer_kind(text), "paid_offer", text)
        self.assertIsNone(pt.offer_kind("they replied"))


class FollowupsFirstWeek(unittest.TestCase):
    def test_default_is_one_follow_up(self):
        self.assertEqual(pa.DEFAULT_FOLLOWUPS, 1)

    def test_first_week_holds_follow_ups(self):
        self.assertEqual(pa.first_week_ends(NOW - timedelta(days=2), NOW), NOW + timedelta(days=5))
        self.assertIsNone(pa.first_week_ends(NOW - timedelta(days=9), NOW))
        self.assertIsNone(pa.first_week_ends(None, NOW))
        naive = (NOW - timedelta(days=1)).replace(tzinfo=None)
        self.assertEqual(pa.first_week_ends(naive, NOW), NOW + timedelta(days=6))


class ClosedDeals(unittest.TestCase):
    def test_closing_after_agreement_is_not_a_brand_pass(self):
        self.assertIn("booked", ct.WON_STAGES)
        self.assertNotIn("negotiating", ct.WON_STAGES)  # "budget gone" while negotiating is still the brand passing


class ReplyMistake(unittest.TestCase):
    def test_mistake_chip_logs_nothing(self):
        from services.polly_pain import reply_kind_chips
        ids = [c["id"] for c in reply_kind_chips({"id": 3, "name": "Glow"})]
        self.assertEqual(ids[-1], "checkin_mistake")

    def test_undo_removes_reply_events_and_resets_the_card(self):
        conn = mock.MagicMock()
        cur = conn.cursor.return_value
        cur.fetchall.return_value = [{"occurred_at": datetime(2026, 11, 13, tzinfo=timezone.utc)}]
        out = tr.undo_reported_reply(conn, 3428, 77)
        self.assertEqual(out, {"removed": 1, "logged_on": "2026-11-13"})
        delete_sql, params = cur.execute.call_args_list[0].args
        self.assertIn("DELETE FROM polly_timeline_events", delete_sql)
        self.assertIn("brand_replied_interested", params[2])
        self.assertIn("stage = 'pitched'", cur.execute.call_args_list[1].args[0])
        self.assertEqual(tr.undo_reported_reply(conn, 3428, None), {"removed": 0})

    def test_polly_tool_removes_a_reply_on_request(self):
        state = mock.MagicMock()
        state.user_text = "I can't find their reply, they didn't actually reply"
        with mock.patch.object(pt, "find_brand", return_value={"id": 77, "name": "P. Louise Cosmetics"}), \
                mock.patch.object(tr, "undo_reported_reply", return_value={"removed": 2, "logged_on": "2026-11-13"}):
            out = pt.log_brand_update(state, {"event": "reply_mistake", "brand_name": "P. Louise"})
        self.assertEqual((out["status"], out["logged_on"]), ("reply_removed", "2026-11-13"))

    def test_new_button_wording_is_still_a_vague_reply(self):
        self.assertTrue(pt.vague_reply_text("Got a reply from Huda Beauty?"))


if __name__ == "__main__":
    unittest.main()
