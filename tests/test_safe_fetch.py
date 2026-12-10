"""Scrapers in crons never read unbounded pages or run regexes on them (Dec 10 2026 freeze)."""
import time
import unittest
from unittest.mock import MagicMock, patch

from services import safe_fetch


class SafeFetch(unittest.TestCase):
    def test_emails_found_in_linear_time_on_a_hostile_page(self):
        hostile = ("a" * 2_000_000) + " hi@shop.com " + ("x.y" * 300_000) + "@" + ("b." * 200_000)
        t = time.monotonic()
        found = safe_fetch.emails_in(hostile)
        self.assertLess(time.monotonic() - t, 2.0)
        self.assertIn("hi@shop.com", found)

    def test_encoded_at_signs(self):
        self.assertEqual(safe_fetch.emails_in("mail: team%40brand.co.uk"), ["team@brand.co.uk"])

    def test_reads_at_most_max_bytes(self):
        resp = MagicMock(encoding="utf-8")
        resp.iter_content.return_value = iter([b"x" * 65536] * 1000)  # 65 MB "endless" page
        with patch.object(safe_fetch.requests, "get", return_value=resp):
            _, text = safe_fetch.fetch_text("https://slow.example", max_bytes=200_000)
        self.assertEqual(len(text), 200_000)
        resp.close.assert_called_once()
