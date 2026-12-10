"""Polly answers in the creator's language, including her ready-made (server-written) lines.

Dec 2026 review: creators chatting in Persian or Spanish got the AI's answers in their language but every
server-written line ("Here's your reply to IT Cosmetics…", "Let's keep them rolling…") in English, mid-conversation.
The chat language is detected from what the creator types (script first, then common words), remembered in
Polly's notes, and server lines are translated once with a cheap call. English costs nothing.
"""
from __future__ import annotations

import re
from typing import Dict, Optional

_WORD = re.compile(r"[^\W\d_]+", re.UNICODE)

# A few very common words per language: enough to tell a short chat message apart from English.
_STOP = {
    "en": {"the", "and", "you", "my", "to", "is", "for", "what", "how", "can", "it", "of", "me", "a", "i", "do",
           "this", "that", "with", "pitch", "reply", "please", "brand", "brands", "write", "send", "show", "find"},
    "es": {"el", "la", "los", "las", "que", "de", "y", "para", "por", "con", "una", "un", "mas", "más", "vamos",
           "vale", "quiero", "como", "cómo", "mi", "tengo", "hola", "gracias", "marca", "marcas", "correo", "si", "sí"},
    "fr": {"le", "la", "les", "et", "pour", "avec", "une", "un", "je", "mon", "ma", "est", "pas", "bonjour",
           "merci", "marque", "marques", "comment", "quoi", "des", "du", "vous"},
    "pt": {"o", "os", "as", "que", "para", "com", "uma", "um", "eu", "meu", "minha", "não", "nao", "obrigado",
           "obrigada", "marca", "marcas", "como", "isso", "você", "voce"},
    "de": {"der", "die", "das", "und", "ich", "mein", "meine", "nicht", "ist", "für", "mit", "eine", "ein", "danke",
           "marke", "marken", "wie", "was"},
    "it": {"il", "lo", "gli", "che", "per", "con", "una", "uno", "io", "mio", "mia", "non", "grazie", "marca",
           "marchi", "come", "cosa"},
}
_NAMES = {"es": "Spanish", "fr": "French", "pt": "Portuguese", "de": "German", "it": "Italian"}

_SCRIPTS = [
    ("fa", re.compile(r"[پچژگکی]")),          # Persian letters (checked before Arabic)
    ("ar", re.compile(r"[؀-ۿ]")),
    ("ru", re.compile(r"[Ѐ-ӿ]")),
    ("he", re.compile(r"[֐-׿]")),
    ("hi", re.compile(r"[ऀ-ॿ]")),
    ("ja", re.compile(r"[぀-ヿ]")),
    ("zh", re.compile(r"[一-鿿]")),
    ("ko", re.compile(r"[가-힯]")),
    ("th", re.compile(r"[฀-๿]")),
    ("el", re.compile(r"[Ͱ-Ͽ]")),
    ("tr", re.compile(r"[ğışĞİŞ]")),
]
_SCRIPT_NAMES = {"fa": "Persian (Farsi)", "ar": "Arabic", "ru": "Russian", "he": "Hebrew", "hi": "Hindi",
                 "ja": "Japanese", "zh": "Chinese", "ko": "Korean", "th": "Thai", "el": "Greek", "tr": "Turkish"}


def detect(text: str) -> Optional[str]:
    """Language code of a typed message, 'en', or None when it's too short to tell (a brand name, "ok")."""
    text = (text or "").strip()
    letters = [c for c in text if c.isalpha()]
    if len(letters) < 3:
        return None
    arabic = len(re.findall(r"[\u0600-\u06FF]", text))
    if arabic >= max(2, len(letters) // 3):
        # Persian uses Arabic script plus a few letters of its own (and its own yeh / kaf).
        return "fa" if re.search(r"[پچژگکی]", text) else "ar"
    for code, rx in _SCRIPTS:
        if code in ("fa", "ar"):
            continue
        hits = len(rx.findall(text))
        if code == "tr":
            if hits >= 2:
                return code
            continue
        if hits >= max(2, len(letters) // 3):
            return code
    words = [w.lower() for w in _WORD.findall(text)]
    if len(words) < 2:
        return None
    scores = {lang: sum(1 for w in words if w in stop) for lang, stop in _STOP.items()}
    best = max(scores, key=scores.get)
    if scores[best] == 0:
        return None
    if best != "en" and scores[best] >= 2 and scores[best] > scores["en"]:
        return best
    return "en" if scores["en"] >= scores[best] else None


def remember(notes: Dict, text: str) -> Optional[str]:
    """Update notes['chat_lang'] from what the creator typed. Returns the language to answer in."""
    found = detect(text)
    if found:
        notes["chat_lang"] = found
    return notes.get("chat_lang")


def name_of(code: Optional[str]) -> str:
    return _NAMES.get(code or "") or _SCRIPT_NAMES.get(code or "") or ""


_SYSTEM = (
    "Translate the message into {lang}. Keep the meaning, tone and length. Keep **bold** markers, line breaks, "
    "brand names, product names, email addresses, URLs, prices and numbers exactly as they are. "
    "Return JSON {{\"text\": \"...\"}} only."
)


def localize(text: str, code: Optional[str], translate=None) -> str:
    """Server-written line in the chat language. English, unknown, or any failure: the original text."""
    if not text or not code or code == "en" or not name_of(code):
        return text
    try:
        if translate is None:
            from services.pitch_writer import gemini_json as translate
        out = translate(_SYSTEM.format(lang=name_of(code)), text, max_tokens=900) or {}
        got = str(out.get("text") or "").strip()
        # Never lose content: a translation far shorter than the original is a cut-off answer.
        return got if got and len(got) >= len(text) * 0.4 else text
    except Exception as err:  # noqa: BLE001
        print(f"[Polly] localize skipped: {err}")
        return text
