"""Extract a recipe from an image or PDF with the Gemini API (free tier).

The result is only a draft: the editor fills the form and the user reviews it
before anything is saved. Uses the standard library only (no new dependency).
"""
from __future__ import annotations

import base64
import json
import os
import re
import urllib.error
import urllib.request

API_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
MODEL = "gemini-2.5-flash"  # free tier; see README for the data-use trade-off
MAX_BYTES = 10 * 1024 * 1024  # 10 MB

# Magic bytes -> media type. Checked against the content, not the file name.
_SIGNATURES = (
    (b"%PDF-", "application/pdf"),
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"RIFF", "image/webp"),  # confirmed below: bytes 8:12 must be WEBP
)

PROMPT = """You extract a single recipe from the attached document or photo.
Return ONLY a JSON object (no prose, no code fence) with these keys:

title_en, title_he        : recipe title in English and Hebrew
category                  : one of {categories}
servings                  : integer
time_en, time_he          : total time, e.g. "30 minutes" / "30 דקות"
level_en, level_he        : one of {levels_en} / {levels_he}
description_en, description_he : one or two sentences
ingredients_en, ingredients_he : one ingredient per line
instructions_en, instructions_he : one step per line, in order
uncertain                 : list of field names you could not read clearly

Rules:
- If the source is in Hebrew, write the English version as a faithful translation,
  and vice versa. Keep quantities and units exactly as written in the source.
- If a value is missing, use an empty string (or 4 for servings) and list the field in "uncertain".
- Do not invent ingredients or steps.
"""


def detect_media_type(data: bytes) -> str | None:
    """Return the media type from the file's content, or None if unsupported."""
    for sig, media in _SIGNATURES:
        if data.startswith(sig):
            if media == "image/webp" and data[8:12] != b"WEBP":
                continue
            return media
    return None


def _inline_part(data: bytes, media: str) -> dict:
    """Gemini takes images and PDFs as base64 inline data."""
    return {"inline_data": {"mime_type": media,
                            "data": base64.standard_b64encode(data).decode("ascii")}}


def _extract_json(text: str) -> dict:
    """Parse the model's reply; tolerate stray text around the JSON object."""
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1 or end < start:
        raise ValueError("The model did not return JSON.")
    try:
        return json.loads(text[start:end + 1])
    except json.JSONDecodeError as exc:
        raise ValueError(f"Could not parse the model's JSON: {exc}") from exc


def _as_lines(value) -> str:
    if isinstance(value, list):
        return "\n".join(str(v).strip() for v in value if str(v).strip())
    return str(value or "").strip()


def normalize(raw: dict, categories: set[str], levels_en: list[str],
              levels_he: list[str]) -> dict:
    """Clean the model output into the editor's form fields."""
    def text(key: str) -> str:
        return str(raw.get(key) or "").strip()

    category = text("category")
    if category not in categories:
        category = ""
    try:
        servings = max(1, min(99, int(raw.get("servings") or 4)))
    except (TypeError, ValueError):
        servings = 4

    level_en = text("level_en") if text("level_en") in levels_en else levels_en[0]
    level_he = text("level_he") if text("level_he") in levels_he else levels_he[0]

    uncertain = raw.get("uncertain") or []
    if not isinstance(uncertain, list):
        uncertain = []

    return {
        "title_en": text("title_en"), "title_he": text("title_he"),
        "category": category, "servings": servings,
        "time_en": text("time_en"), "time_he": text("time_he"),
        "level_en": level_en, "level_he": level_he,
        "description_en": text("description_en"),
        "description_he": text("description_he"),
        "ingredients_en": _as_lines(raw.get("ingredients_en")),
        "ingredients_he": _as_lines(raw.get("ingredients_he")),
        "instructions_en": _as_lines(raw.get("instructions_en")),
        "instructions_he": _as_lines(raw.get("instructions_he")),
        "uncertain": [str(u) for u in uncertain if str(u).strip()],
    }


def _call_api(payload: dict, api_key: str, timeout: int = 120) -> str:
    req = urllib.request.Request(
        API_URL.format(model=MODEL), data=json.dumps(payload).encode("utf-8"), method="POST",
        headers={"x-goog-api-key": api_key, "content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Gemini API error {exc.code}") from exc
    candidates = body.get("candidates") or []
    if not candidates:
        raise RuntimeError("Gemini returned no answer (the file may have been blocked).")
    parts = (candidates[0].get("content") or {}).get("parts") or []
    return "".join(part.get("text", "") for part in parts)


def extract_recipe(data: bytes, *, categories: set[str], levels_en: list[str],
                   levels_he: list[str], api_key: str | None = None,
                   call=_call_api) -> dict:
    """Return normalized form fields for the recipe in `data`.

    `call` is injectable so tests can run without network access.
    """
    if len(data) > MAX_BYTES:
        raise ValueError("The file is larger than 10 MB.")
    media = detect_media_type(data)
    if media is None:
        raise ValueError("Only PNG, JPEG, WebP images and PDF files are supported.")
    key = api_key if api_key is not None else os.environ.get("GEMINI_API_KEY", "")
    if not key:
        raise RuntimeError("GEMINI_API_KEY is not set on the server.")

    prompt = PROMPT.format(categories=", ".join(sorted(categories)),
                           levels_en=", ".join(levels_en),
                           levels_he=", ".join(levels_he))
    payload = {
        "contents": [{"role": "user", "parts": [
            _inline_part(data, media),
            {"text": prompt},
        ]}],
        "generationConfig": {
            "responseMimeType": "application/json",
            "maxOutputTokens": 8192,
            "temperature": 0.2,
        },
    }
    reply = call(payload, key)
    return normalize(_extract_json(reply), categories, levels_en, levels_he)
