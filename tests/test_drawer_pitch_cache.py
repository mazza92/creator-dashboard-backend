"""Pitch drawer: a reopened brand reuses the saved pitch (no AI call); rewrites are capped per brand per day."""
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from app import app
from routes import polly as routes_polly
from services import drawer_pitch_cache as dpc

NOW = datetime(2026, 12, 9, 12, tzinfo=timezone.utc)
PITCH = {"brand_id": 42, "brand_name": "Anua", "email": "hi@anua.com", "subject": "UGC idea", "body": "Hi Anua"}


class CacheRules(unittest.TestCase):
    def test_saved_pitch_is_reused_until_sent_or_old(self):
        notes = dpc.remember({}, 42, PITCH, {"tone": "friendly"}, now=NOW)
        self.assertEqual(dpc.cached(notes, 42, now=NOW)["pitch"], PITCH)
        self.assertIsNone(dpc.cached(notes, 42, now=NOW + timedelta(days=8)))
        notes["pitch_outbox"] = {"42": {"sent_at": "2026-12-09"}}
        self.assertIsNone(dpc.cached(notes, 42, now=NOW))

    def test_rewrites_count_per_day(self):
        notes = {}
        for _ in range(3):
            dpc.count_rewrite(notes, 42, now=NOW)
        self.assertEqual(dpc.rewrites_today(notes, 42, now=NOW), 3)
        self.assertEqual(dpc.rewrites_today(notes, 42, now=NOW + timedelta(days=1)), 0)
        self.assertTrue(dpc.is_rewrite({"tone": "bold"}))
        self.assertFalse(dpc.is_rewrite({"brand_id": 42}))


class Route(unittest.TestCase):
    def _post(self, body, notes, tool, held=True, balance=None):
        conn = MagicMock()
        saved = {}

        def save(_conn, _cid, _messages, _suggested, notes=None):
            saved["notes"] = notes

        with patch.object(routes_polly, "_creator_auth", return_value=(7, conn, {"first_name": "Maya", "user_id": 3})), \
             patch.object(routes_polly, "load_thread", return_value={"notes": notes, "messages": []}), \
             patch.object(routes_polly, "save_thread", side_effect=save), \
             patch.object(routes_polly, "_load_scrape", return_value={}), \
             patch.object(routes_polly, "_unlock_balance", return_value=balance or {"remaining": 2}), \
             patch.object(routes_polly, "_brand_held", return_value=held), \
             patch.object(routes_polly, "_log_polly_event"), \
             patch("services.polly_autopilot.gmail_connected_at", return_value=None), \
             patch("services.polly_tools.run_tool", side_effect=tool):
            resp = app.test_client().post("/api/polly/pitch/draft", json=body)
        return resp, saved

    def test_reopen_returns_saved_pitch_without_writing(self):
        notes = dpc.remember({}, 42, PITCH, {"tone": "friendly"})
        tool = MagicMock()
        resp, saved = self._post({"brand_id": 42}, notes, tool)
        data = resp.get_json()
        tool.assert_not_called()
        self.assertTrue(data["cached"])
        self.assertEqual(data["pitch"]["subject"], "UGC idea")
        self.assertEqual(saved["notes"]["pitch_outbox"]["42"]["subject"], "UGC idea")  # Send uses it

    def test_saved_pitch_not_reused_when_credit_was_released(self):
        notes = dpc.remember({}, 42, PITCH, {})

        def tool(state, name, args):
            state.pitch = dict(PITCH, subject="Fresh")
            return {"ok": True, "status": "drafted"}
        resp, _ = self._post({"brand_id": 42}, notes, tool, held=False)
        self.assertEqual(resp.get_json()["pitch"]["subject"], "Fresh")

    def test_sixth_rewrite_today_is_refused(self):
        notes = dpc.remember({}, 42, PITCH, {})
        for _ in range(dpc.REWRITES_PER_DAY):
            dpc.count_rewrite(notes, 42)
        tool = MagicMock()
        resp, _ = self._post({"brand_id": 42, "tone": "bold"}, notes, tool)
        data = resp.get_json()
        tool.assert_not_called()
        self.assertEqual(data["status"], "rewrite_limit")
        self.assertEqual(data["pitch"]["subject"], "UGC idea")

    def test_rewrite_is_counted(self):
        def tool(state, name, args):
            state.pitch = dict(PITCH, subject="Bolder")
            return {"ok": True, "status": "drafted"}
        resp, saved = self._post({"brand_id": 42, "tone": "bold"}, {}, tool)
        self.assertEqual(resp.get_json()["pitch"]["subject"], "Bolder")
        self.assertEqual(dpc.rewrites_today(saved["notes"], 42), 1)
        self.assertEqual(dpc.cached(saved["notes"], 42)["pitch"]["subject"], "Bolder")
