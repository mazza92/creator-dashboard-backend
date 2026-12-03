import unittest
from unittest import mock

from services.atlas import brand_requests as br


class Normalize(unittest.TestCase):
    def test_normalize(self):
        self.assertEqual(br.normalize("K-Secret "), "ksecret")
        self.assertEqual(br.record(mock.MagicMock(), 5, " "), {"requested": False})


class Process(unittest.TestCase):
    """Dec 2026: "I want Ksecret" -> Polly could only say "paste their email"."""

    def _run(self, due, existing=None, located=None, allowed=True):
        conn = mock.MagicMock()
        marks, submitted, verified = [], [], []
        with mock.patch.object(br, "ensure_table"), \
                mock.patch.object(br, "_due", return_value=due), \
                mock.patch.object(br, "_mark", side_effect=lambda c, k, s, b: marks.append((k, s, b))), \
                mock.patch("services.atlas.identity.find_existing", return_value=existing), \
                mock.patch("services.atlas.budget.allowed", return_value=allowed):
            out = br.process(conn, locate=lambda c, name: located,
                             submit_fn=lambda c, raw, src: submitted.append((raw, src)) or
                             {"brand_id": 900, "outcome": "created"},
                             verify_fn=lambda c, bid: verified.append(bid))
        return out, marks, submitted, verified

    def test_found_brand_goes_through_atlas_intake_and_inbox_check(self):
        out, marks, submitted, verified = self._run(
            [{"normalized": "ksecret", "name": "Ksecret", "asks": 2}],
            located={"website": "https://ksecret.com", "email": "collab@ksecret.com"})
        self.assertEqual(out["added"], 1)
        raw, src = submitted[0]
        self.assertEqual((raw["brand_name"], raw["website"], src), ("Ksecret", "https://ksecret.com", br.SOURCE))
        self.assertEqual(marks, [("ksecret", "added", 900)])
        self.assertEqual(verified, [900])

    def test_brand_we_already_have_is_just_linked(self):
        out, marks, submitted, _ = self._run([{"normalized": "gucci", "name": "Gucci", "asks": 1}], existing=42)
        self.assertEqual((out["already_had"], submitted), (1, []))
        self.assertEqual(marks, [("gucci", "added", 42)])

    def test_not_found_and_no_budget(self):
        out, marks, _, _ = self._run([{"normalized": "zzz", "name": "Zzz", "asks": 1}], located={"website": ""})
        self.assertEqual(marks, [("zzz", "not_found", None)])
        out, marks, _, _ = self._run([{"normalized": "zzz", "name": "Zzz", "asks": 1}], located={}, allowed=False)
        self.assertEqual((out["no_budget"], marks), (1, []))


class Notify(unittest.TestCase):
    def test_creator_is_told_with_a_pitch_chip(self):
        conn = mock.MagicMock()
        conn.cursor.return_value.fetchall.return_value = [
            {"id": 1, "creator_id": 4865, "name": "ksecret", "brand_id": 900, "brand_name": "Ksecret"}]
        notes = []
        with mock.patch.object(br, "ensure_table"):
            sent = br.notify(conn, post_fn=lambda c, cid, text, chips, **kw: notes.append((cid, text, chips)))
        self.assertEqual(sent, 1)
        cid, text, chips = notes[0]
        self.assertEqual(cid, 4865)
        self.assertIn("**Ksecret**", text)
        self.assertEqual((chips[0]["action"], chips[0]["brand_id"]), ("generate_pitch", 900))


class Wiring(unittest.TestCase):
    def test_source_is_accepted_and_live(self):
        from services import brand_autopublish as ap
        from services.atlas.intake import SOURCES
        self.assertIn(br.SOURCE, SOURCES)
        self.assertEqual(ap.DEFAULT_MODES[br.SOURCE], ap.LIVE)


if __name__ == "__main__":
    unittest.main()
