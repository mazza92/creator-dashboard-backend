import unittest
from unittest import mock

from services.atlas import upgrade as up

BRAND = {"id": 9, "brand_name": "Glow Co", "website": "https://glowco.com", "contact_email": "support@glowco.com"}


class TestSupportUpgrade(unittest.TestCase):
    """Dec 3 2026: support@-only brands get a creator/marketing inbox when Hunter has one, never a worse kind."""

    def _one(self, candidates, statuses, allowed=True):
        swaps, records = [], []
        verify = mock.MagicMock(side_effect=list(statuses))
        with mock.patch("services.atlas.budget.allowed", return_value=allowed), \
                mock.patch("services.contact_repair.known_bad", return_value=[]), \
                mock.patch("services.contact_repair.hunter_alternatives", return_value=candidates) as alts, \
                mock.patch("services.contact_repair.hunter_verify", verify), \
                mock.patch("services.contact_repair._swap", side_effect=lambda *a: swaps.append(a)), \
                mock.patch.object(up, "_record", side_effect=lambda c, b, o, old, new: records.append((o, new))):
            out = up.upgrade_one(mock.MagicMock(), dict(BRAND))
        return out, swaps, records, verify, alts

    def test_marketing_inbox_replaces_support(self):
        out, swaps, records, _verify, _ = self._one(
            [{"email": "press@glowco.com"}, {"email": "marketing@glowco.com"}], ["valid"])
        self.assertEqual(out, "upgraded")
        self.assertEqual(swaps[0][3], "marketing@glowco.com")
        self.assertEqual(swaps[0][5], up.REASON)
        self.assertEqual(records, [("upgraded", "marketing@glowco.com")])

    def test_worse_kinds_are_not_even_verified(self):
        out, swaps, records, verify, _ = self._one([{"email": "press@glowco.com"}, {"email": "info@glowco.com"}], [])
        self.assertEqual(out, "none_better")
        verify.assert_not_called()
        self.assertEqual((swaps, records), ([], [("none_better", None)]))

    def test_no_budget_spends_nothing_and_retries_later(self):
        out, swaps, records, _verify, alts = self._one([{"email": "creators@glowco.com"}], [], allowed=False)
        self.assertEqual(out, "no_budget")
        alts.assert_not_called()
        self.assertEqual((swaps, records), ([], []))

    def test_undeliverable_candidate_keeps_support(self):
        out, swaps, _records, _verify, _ = self._one([{"email": "creators@glowco.com"}], ["invalid"])
        self.assertEqual((out, swaps), ("none_better", []))

    def test_run_bills_the_replace_purpose_and_stops_without_budget(self):
        seen = []

        def one(conn, brand, http=None):
            from services.atlas import budget
            seen.append(budget.current_purpose())
            return "no_budget"

        with mock.patch.object(up, "_due", return_value=[dict(BRAND), {**BRAND, "id": 10}]), \
                mock.patch.object(up, "upgrade_one", side_effect=one):
            out = up.run(mock.MagicMock(), limit=2)
        self.assertEqual(seen, ["replace"])
        self.assertEqual((out["no_budget"], out["tried"]), (1, 0))


if __name__ == "__main__":
    unittest.main()
