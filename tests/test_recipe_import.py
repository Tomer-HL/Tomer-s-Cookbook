"""Tests for the AI recipe import. No network: the API call is replaced by a fake.

Run:  python -m unittest discover -s tests -v
"""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import recipe_import as ri  # noqa: E402

CATEGORIES = {"entrees", "mains", "sides", "bread", "desserts"}
LEVELS_EN = ["Easy", "Medium", "Hard"]
LEVELS_HE = ["קל", "בינוני", "מאתגר"]

PDF = b"%PDF-1.7\n" + b"0" * 64
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64
JPEG = b"\xff\xd8\xff\xe0" + b"0" * 64
WEBP = b"RIFF\x00\x00\x00\x00WEBPVP8 " + b"0" * 64

GOOD_REPLY = {
    "title_en": "Arayes", "title_he": "עראייס",
    "category": "mains", "servings": "4",
    "time_en": "45 minutes", "time_he": "45 דקות",
    "level_en": "Medium", "level_he": "בינוני",
    "description_en": "Pita stuffed with spiced meat.",
    "description_he": "פיתה ממולאת בבשר מתובל.",
    "ingredients_en": ["500 g ground beef", "1 onion"],
    "ingredients_he": ["500 גרם בשר טחון", "בצל אחד"],
    "instructions_en": ["Mix the meat.", "Fill the pita and grill."],
    "instructions_he": ["מערבבים את הבשר.", "ממלאים את הפיתה ומגרילים."],
    "uncertain": ["servings"],
}


def fake_call(reply, sink=None):
    """Return a call(payload, key) stub that replies with `reply` text."""
    def call(payload, key):
        if sink is not None:
            sink.append((payload, key))
        return reply if isinstance(reply, str) else json.dumps(reply, ensure_ascii=False)
    return call


def run(data, reply=GOOD_REPLY, **kw):
    return ri.extract_recipe(
        data, categories=CATEGORIES, levels_en=LEVELS_EN, levels_he=LEVELS_HE,
        api_key=kw.pop("api_key", "test-key"), call=kw.pop("call", fake_call(reply)), **kw)


class DetectMediaType(unittest.TestCase):
    def test_recognises_supported_types(self):
        self.assertEqual(ri.detect_media_type(PDF), "application/pdf")
        self.assertEqual(ri.detect_media_type(PNG), "image/png")
        self.assertEqual(ri.detect_media_type(JPEG), "image/jpeg")
        self.assertEqual(ri.detect_media_type(WEBP), "image/webp")

    def test_rejects_unknown_content(self):
        self.assertIsNone(ri.detect_media_type(b"GIF89a....."))
        self.assertIsNone(ri.detect_media_type(b"RIFF....WAVE...."))  # RIFF but not WEBP

    def test_ignores_file_name_and_trusts_content(self):
        # A PDF renamed to .jpg is still a PDF.
        self.assertEqual(ri.detect_media_type(PDF), "application/pdf")


class Payload(unittest.TestCase):
    def test_pdf_is_sent_as_document_block(self):
        sink = []
        run(PDF, call=fake_call(GOOD_REPLY, sink))
        payload, key = sink[0]
        block = payload["messages"][0]["content"][0]
        self.assertEqual(block["type"], "document")
        self.assertEqual(block["source"]["media_type"], "application/pdf")
        self.assertEqual(key, "test-key")
        self.assertEqual(payload["model"], ri.MODEL)

    def test_image_is_sent_as_image_block(self):
        sink = []
        run(PNG, call=fake_call(GOOD_REPLY, sink))
        block = sink[0][0]["messages"][0]["content"][0]
        self.assertEqual(block["type"], "image")
        self.assertEqual(block["source"]["media_type"], "image/png")

    def test_prompt_lists_allowed_categories(self):
        sink = []
        run(JPEG, call=fake_call(GOOD_REPLY, sink))
        text = sink[0][0]["messages"][0]["content"][1]["text"]
        for cat in CATEGORIES:
            self.assertIn(cat, text)


class Normalize(unittest.TestCase):
    def test_maps_fields_and_joins_lists(self):
        out = run(PDF)
        self.assertEqual(out["title_en"], "Arayes")
        self.assertEqual(out["category"], "mains")
        self.assertEqual(out["servings"], 4)
        self.assertEqual(out["ingredients_en"], "500 g ground beef\n1 onion")
        self.assertEqual(out["instructions_he"], "מערבבים את הבשר.\nממלאים את הפיתה ומגרילים.")
        self.assertEqual(out["uncertain"], ["servings"])

    def test_unknown_category_is_cleared(self):
        out = run(PDF, reply={**GOOD_REPLY, "category": "soups"})
        self.assertEqual(out["category"], "")

    def test_unknown_level_falls_back_to_first_option(self):
        out = run(PDF, reply={**GOOD_REPLY, "level_en": "Impossible", "level_he": "לא ידוע"})
        self.assertEqual(out["level_en"], "Easy")
        self.assertEqual(out["level_he"], "קל")

    def test_servings_are_clamped(self):
        self.assertEqual(run(PDF, reply={**GOOD_REPLY, "servings": 500})["servings"], 99)
        self.assertEqual(run(PDF, reply={**GOOD_REPLY, "servings": "abc"})["servings"], 4)

    def test_missing_fields_become_empty(self):
        out = run(PDF, reply={"title_en": "Only title"})
        self.assertEqual(out["title_he"], "")
        self.assertEqual(out["ingredients_en"], "")
        self.assertEqual(out["uncertain"], [])

    def test_tolerates_prose_around_json(self):
        reply = "Here is the recipe:\n" + json.dumps(GOOD_REPLY, ensure_ascii=False) + "\nDone."
        self.assertEqual(run(PNG, reply=reply)["title_he"], "עראייס")


class Errors(unittest.TestCase):
    def test_file_too_large(self):
        with self.assertRaises(ValueError):
            run(PDF + b"0" * ri.MAX_BYTES)

    def test_unsupported_type(self):
        with self.assertRaises(ValueError):
            run(b"not a recipe at all")

    def test_missing_api_key(self):
        with self.assertRaises(RuntimeError):
            ri.extract_recipe(PDF, categories=CATEGORIES, levels_en=LEVELS_EN,
                              levels_he=LEVELS_HE, api_key="", call=fake_call(GOOD_REPLY))

    def test_reply_without_json(self):
        with self.assertRaises(ValueError):
            run(PDF, reply="I cannot read this file.")

    def test_reply_with_broken_json(self):
        with self.assertRaises(ValueError):
            run(PDF, reply='{"title_en": "Arayes",,}')


if __name__ == "__main__":
    unittest.main()
