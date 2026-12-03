import unittest
from unittest import mock

from services import radar_contact as rc

ROW = {"name": "Glow Co", "website": None, "contact_checked_at": None, "tiktok_handle": "glowco"}


class TestRadarHunterBudget(unittest.TestCase):
    """Dec 3 2026: Radar's Hunter lookups skipped the Atlas budget and hunter_usage, so pacing couldn't see them."""

    def _find(self, allowed):
        kinds = []

        def spend(conn, kind):
            kinds.append(kind)
            return allowed

        with mock.patch.object(rc, "_load", return_value=dict(ROW)), \
                mock.patch("services.contact_repair._spend", side_effect=spend), \
                mock.patch.object(rc, "hunter_lookup", return_value=("glow.co", "creators@glow.co", 10)) as lookup, \
                mock.patch.object(rc, "website_email", return_value=""):
            out = rc.find_contact(mock.MagicMock(), 5)
        return out, kinds, lookup

    def test_lookup_is_billed_to_the_budget(self):
        out, kinds, lookup = self._find(True)
        self.assertEqual(kinds, ["radar_company"])
        lookup.assert_called_once()
        self.assertEqual(out["email"], "creators@glow.co")

    def test_budget_refusal_skips_hunter(self):
        out, kinds, lookup = self._find(False)
        self.assertEqual(kinds, ["radar_company"])
        lookup.assert_not_called()
        self.assertEqual((out["email"], out["source"]), ("", "tiktok_dm"))


if __name__ == "__main__":
    unittest.main()
