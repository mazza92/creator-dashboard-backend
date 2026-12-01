"""Thanos starter mode: a new Pro creator's first pitches go where replies are most likely."""
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from services.thanos import engine as E
from services.thanos import model as M
from services.thanos import signals as S
from services.thanos.profile import CreatorProfile
from services.thanos.starter import STARTER_SENDS, starter_phase

NOW = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)


class Cur:
    def __init__(self, row=None, fail=False):
        self.row, self.fail = row, fail

    def execute(self, sql, params=None):
        if self.fail:
            raise RuntimeError("db down")

    def fetchone(self):
        return self.row


class Conn:
    def __init__(self, row=None, fail=False):
        self.cur = Cur(row, fail)

    def cursor(self, *a, **k):
        return self.cur

    def rollback(self):
        pass


class PhaseTests(unittest.TestCase):
    def test_new_pro_without_a_reply_is_a_starter(self):
        out = starter_phase(Conn(("pro", NOW - timedelta(days=3), 12, False)), 7, now=NOW)
        self.assertEqual(out, {"day": 4, "sends": 12})

    def test_first_reply_ends_it(self):
        self.assertIsNone(starter_phase(Conn(("pro", NOW - timedelta(days=3), 12, True)), 7, now=NOW))

    def test_fortieth_pitch_ends_it(self):
        self.assertIsNone(starter_phase(Conn(("pro", NOW - timedelta(days=3), STARTER_SENDS, False)), 7, now=NOW))

    def test_after_three_weeks_it_ends(self):
        self.assertIsNone(starter_phase(Conn(("pro", NOW - timedelta(days=22), 5, False)), 7, now=NOW))

    def test_free_creators_and_errors_are_not_starters(self):
        self.assertIsNone(starter_phase(Conn(("free", NOW - timedelta(days=1), 0, False)), 7, now=NOW))
        self.assertIsNone(starter_phase(Conn(("pro", None, 0, False)), 7, now=NOW))
        self.assertIsNone(starter_phase(Conn(fail=True), 7, now=NOW))
        self.assertIsNone(starter_phase(None, 7, now=NOW))


class ModelTests(unittest.TestCase):
    def test_starter_weights(self):
        facts = M.Facts(min_followers=8000, email="info@brand.com")
        normal = M.multipliers(facts, 2000, M.Evidence(sends=4, positive=1, recent_load=4))
        start = M.multipliers(facts, 2000, M.Evidence(sends=4, positive=1, recent_load=4), starter=True)
        self.assertLess(start["reach"], normal["reach"])          # stretch brand: wait for a first reply
        self.assertLess(start["inbox"], normal["inbox"])          # info@ pushed further down
        self.assertEqual(start["proven"], M.STARTER_PROVEN)       # answered creators before
        self.assertNotIn("proven", normal)
        self.assertLess(start["fatigue"], normal["fatigue"])      # spread across proven brands

    def test_kit_opens_count_a_little(self):
        out = M.multipliers(M.Facts(email="pr@b.com"), 2000, M.Evidence(sends=3, kit_opens=1), starter=True)
        self.assertEqual(out["looked"], M.STARTER_LOOKED)


def _brand(i, cat="skincare", **kw):
    row = {"id": i, "brand_name": f"Brand {i}", "category": cat, "contact_email": f"pr@b{i}.com",
           "min_followers": None, "slug": f"b{i}"}
    row.update(kw)
    return row


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.prof = CreatorProfile(creator_id=7, followers=3000, interests=["skincare"], categories=["skincare"])
        self.stats = S.Stats(total=M.Evidence(sends=5000, positive=150))
        self.stats.brand[50] = M.Evidence(sends=6, positive=1)                   # proven
        self.stats.brand[51] = M.Evidence(sends=9, positive=2, recent_load=8)    # proven but crowded
        self.stats.brand[52] = M.Evidence(sends=5, kit_opens=2)                  # opened a creator's kit
        for p in [patch.object(E, "load_profile", return_value=self.prof),
                  patch.object(E.S, "load", return_value=self.stats),
                  patch.object(E, "_fit", return_value={"overall_score": 60}),
                  patch.object(E, "_blocked", return_value=False)]:
            p.start()
            self.addCleanup(p.stop)

    def _run(self, starter, surface="autopilot", n=4):
        calls = []

        def fetch(conn, sql, params):
            calls.append(params)
            if params["ids"] != [0]:  # the starter's first step: proven brands by id
                return [_brand(i) for i in params["ids"] if i in (50, 51, 52)]
            # regular niche level: a recruiting brand with gifting proof would normally rank high
            return [_brand(1, roster_is_open=1, gifting_confirmed_at="2026-11-01"), _brand(2), _brand(3), _brand(51)]

        with patch.object(E, "starter_phase", return_value=starter), patch.object(E, "_fetch", side_effect=fetch):
            return E.rank(None, 7, surface=surface, n=n), calls

    def test_starter_gets_proven_niche_brands_first(self):
        r, calls = self._run({"day": 2, "sends": 5}, n=5)
        self.assertTrue(r.starter)
        self.assertEqual(r.ids()[:2], [50, 52])              # replied first, then opened-a-kit, in their niche
        self.assertNotEqual(r.ids().index(51), 0)            # crowded proven brand not in the first step
        self.assertTrue(all(c.get("starter") for c in r.brands))
        self.assertEqual(calls[0]["cats"], ["skincare"])     # still strictly their niche

    def test_non_starters_rank_as_before(self):
        r, calls = self._run(None)
        self.assertFalse(r.starter)
        self.assertTrue(all(c["ids"] == [0] for c in calls))  # no proven-first step
        self.assertFalse(any(c.get("starter") for c in r.brands))

    def test_starter_mode_only_on_pitching_surfaces(self):
        with patch.object(E, "starter_phase") as phase, patch.object(E, "_fetch", return_value=[]):
            E.rank(None, 7, surface="for_you", n=3)
            E.rank(None, 7, surface="search", n=3)
        phase.assert_not_called()

    def test_starter_list_is_stable_no_exploration(self):
        a, _ = self._run({"day": 1, "sends": 0})
        b, _ = self._run({"day": 1, "sends": 0})
        self.assertEqual(a.ids(), b.ids())


class AutopilotOrderTests(unittest.TestCase):
    def _pick(self, starter):
        from routes import polly_autopilot as R
        ranking = E.Ranking(brands=[{"id": 1}, {"id": 2}, {"id": 3}], starter=starter)
        with patch("services.thanos.rank", return_value=ranking), \
             patch.object(R, "queued_brand_ids", return_value=[]), \
             patch.object(R, "_targets_first", side_effect=lambda c, cid, m, ex, n: m), \
             patch.object(R, "_planned_first", side_effect=lambda c, cid, m: [m[2], m[0], m[1]]) as planned:
            out, _ = R._pick_brands(None, 7, {}, {}, {})
        return [b["id"] for b in out], planned

    def test_old_week_plan_does_not_override_the_starter_order(self):
        ids, planned = self._pick(True)
        self.assertEqual(ids, [1, 2, 3])
        planned.assert_not_called()

    def test_others_keep_their_week_plan_first(self):
        ids, _ = self._pick(False)
        self.assertEqual(ids, [3, 1, 2])
