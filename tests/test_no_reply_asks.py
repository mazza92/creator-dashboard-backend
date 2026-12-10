"""Guard: creator-facing chips never ask whether a brand replied (Dec 2026 product decision).

We sell the outreach work (finding brands, writing and sending pitches, follow-ups), not replies.
"""
import re
import unittest
from datetime import datetime, timedelta, timezone

from services import polly_autopilot, polly_pain, polly_tracker

REPLY_RE = re.compile(r"repl", re.I)


def _assert_clean(test, chips, where):
    for chip in chips:
        test.assertNotEqual(chip.get("id"), "checkin_replied", f"{where}: {chip}")
        test.assertFalse(REPLY_RE.search(str(chip.get("label") or "")), f"{where}: {chip}")


class NoReplyChipsTests(unittest.TestCase):
    def test_tracker_nudge_chips(self):
        for key, chips in polly_tracker.NUDGE_CHIPS.items():
            _assert_clean(self, chips, f"NUDGE_CHIPS[{key}]")

    def test_tracker_nudge_copy_never_asks_about_replies(self):
        for key, copy in polly_tracker.NUDGE_COPY.items():
            self.assertNotRegex(copy.lower(), r"any reply|did you reply|replied|heard back", key)

    def test_checkin_chips(self):
        for early in (True, False):
            chips = polly_pain.checkin_chips({"id": 1, "name": "Glossier"}, task_id=2, early=early)
            _assert_clean(self, chips, f"checkin_chips(early={early})")
        self.assertNotRegex(polly_pain.checkin_ask("Glossier").lower(), r"repl|heard back")

    def test_reply_kind_chips(self):
        _assert_clean(self, polly_pain.reply_kind_chips({"id": 1, "name": "Glossier"}), "reply_kind_chips")

    def test_portfolio_view_alert(self):
        at = datetime.now(timezone.utc) + timedelta(days=2)
        for followup_at in (at, None):
            alert = polly_tracker.portfolio_view_alert("Glossier", 1, followup_at)
            _assert_clean(self, alert["chips"], "portfolio_view_alert")
            self.assertNotRegex(alert["message"].lower(), r"repl")

    def test_autopilot_daily_line(self):
        line = polly_autopilot.daily_line({"tomorrow": [{"brand_id": 1, "brand_name": "Glossier"}]})
        _assert_clean(self, line["chips"], "daily_line")
        self.assertNotRegex(line["text"].lower(), r"repl")


if __name__ == "__main__":
    unittest.main()
