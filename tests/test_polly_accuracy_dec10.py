"""Polly review, Dec 10 2026: creator-logged facts, chat language, 'this brand', duplicate lines."""
import unittest

from services import polly_lang
from services.polly_memory import sanitize_thread
from services.polly_tracker import session_context_text


class Language(unittest.TestCase):
    def test_detects_script_and_common_words(self):
        self.assertEqual(polly_lang.detect("داوو در چه وضعیتی هست"), "fa")
        self.assertEqual(polly_lang.detect("vale vamos a mandar mas emails"), "es")
        self.assertEqual(polly_lang.detect("Write my reply to IT Cosmetics"), "en")
        self.assertIsNone(polly_lang.detect("ok"))

    def test_remember_keeps_last_language_across_short_messages(self):
        notes = {}
        polly_lang.remember(notes, "vale vamos a mandar mas emails")
        polly_lang.remember(notes, "Glossier")  # a brand name alone doesn't switch
        self.assertEqual(notes["chat_lang"], "es")

    def test_localize_translates_server_lines_only_when_needed(self):
        calls = []

        def fake(system, text, max_tokens=0):
            calls.append(system)
            return {"text": "Aquí tienes tu respuesta para **IT Cosmetics**."}
        line = "Here's your reply to **IT Cosmetics**."
        self.assertEqual(polly_lang.localize(line, "en", translate=fake), line)
        self.assertEqual(polly_lang.localize(line, "es", translate=fake),
                         "Aquí tienes tu respuesta para **IT Cosmetics**.")
        self.assertIn("Spanish", calls[0])
        # A failed or cut-off translation keeps the original.
        self.assertEqual(polly_lang.localize(line, "es", translate=lambda *a, **k: {"text": "Aq"}), line)


class LoggedFacts(unittest.TestCase):
    def test_context_uses_plain_words_and_says_who_logged_it(self):
        text = session_context_text({"active_tasks": [
            {"type": "pr_shipped", "brand_name": "Dr.Jart+", "status": "open"},
            {"type": "reply_interested", "brand_name": "IT Cosmetics", "status": "open"},
        ]})
        self.assertNotIn("pr_shipped", text)
        self.assertNotIn("reply_interested", text)
        self.assertIn("creator logged it's shipping: Dr.Jart+", text)
        self.assertIn("LOGGED BY THE CREATOR", text)


class Thread(unittest.TestCase):
    def test_identical_polly_lines_in_a_row_are_kept_once(self):
        line = {"role": "assistant", "content": "MAC is written and waiting."}
        msgs = [{"role": "user", "content": "Write all 3"}, dict(line, id=1), dict(line, id=2), dict(line, id=3),
                {"role": "user", "content": "ok"}, dict(line, id=4)]
        out = sanitize_thread(msgs)["messages"]
        self.assertEqual([m["content"] for m in out],
                         ["Write all 3", "MAC is written and waiting.", "ok", "MAC is written and waiting."])
