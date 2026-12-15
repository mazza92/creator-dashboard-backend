"""My assistant page: real counts, honest states, and only real to-dos."""
import unittest
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

from services import assistant_summary as a

NOW = datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc)  # a Wednesday


def _run(*, is_pro=True, enabled=True, gmail=True, via="gmail", status="active", queue=None, week=None):
    q = {"written": 14, "sent_checked": 12, "contacts_rejected": 2, "ready": 9,
         "next_send": datetime(2026, 12, 16, 14, 0, tzinfo=timezone.utc), "followups_next_7d": 5,
         "held": 0, "held_reason": None}
    q.update(queue or {})
    w = {"pitched": 12, "followups": 4, "kit_views": 3, "replies": 0, "posted": 0, "paid": 0}
    w.update(week or {})
    account = {"connected_at": NOW, "revoked_at": None} if gmail else None
    with patch.object(a, "_queue_counts", return_value=q), patch.object(a, "_lined_up", return_value=23), \
            patch.object(a, "_deals", return_value={"gifted": 1, "paid": 0}), \
            patch.object(a, "_creator", return_value={"subscription_status": status}), \
            patch("services.pro_manager.window_counts", return_value=w), \
            patch("services.polly_autopilot.settings", return_value={"enabled": enabled}), \
            patch("services.polly_gmail.load_account", return_value=account), \
            patch("services.pitch_relay.send_via", return_value=via):
        return a.summary(MagicMock(), 7, is_pro=is_pro, now=NOW)


class AssistantSummary(unittest.TestCase):
    def test_counts_are_what_happened_not_estimates(self):
        out = _run()
        w = out["work"]
        self.assertEqual((w["lined_up"], w["written"], w["contacts_checked"], w["sent"]), (23, 14, 14, 12))
        self.assertEqual((w["followups_sent"], w["followups_scheduled"], w["kit_views"]), (4, 5, 3))
        self.assertTrue(out["running"])
        self.assertEqual(out["attention"], [])
        self.assertIn("2 skipped because they'd bounce", out["workflow"][1]["detail"])
        self.assertIn("today", out["workflow"][3]["detail"])

    def test_pro_without_gmail_needs_it_and_isnt_running(self):
        out = _run(gmail=False)
        self.assertFalse(out["running"])
        self.assertEqual(out["workflow"][3]["state"], "Needs Gmail")
        self.assertEqual(out["attention"][0]["id"], "gmail")
        self.assertTrue(_run(gmail=False, via="newcollab")["running"])  # sending via Newcollab is fine

    def test_no_gmail_offers_send_without_gmail_when_the_relay_is_on(self):
        with patch("services.pitch_relay.relay_available", return_value=True):
            item = _run(gmail=False)["attention"][0]
        self.assertEqual(item["alt"], {"id": "relay", "action": "Send without Gmail"})
        self.assertIn("via Newcollab", item["text"])
        with patch("services.pitch_relay.relay_available", return_value=False):
            self.assertNotIn("alt", _run(gmail=False)["attention"][0])

    def test_paused_past_due_and_held_pitches_are_to_dos(self):
        ids = [x["id"] for x in _run(enabled=False, status="past_due",
                                     queue={"held": 3, "held_reason": "quality:greets_creator:Diksha"})["attention"]]
        self.assertEqual(ids, ["billing", "paused", "held"])
        held = _run(queue={"held": 3, "held_reason": "quality:greets_creator:Diksha"})["attention"][0]
        self.assertIn("your own name", held["text"])

    def test_free_creators_see_the_jobs_as_pro_features(self):
        out = _run(is_pro=False)
        self.assertFalse(out["running"])
        self.assertEqual({s["state"] for s in out["workflow"]}, {"On Pro"})
        self.assertEqual(out["attention"], [])


if __name__ == "__main__":
    unittest.main()
