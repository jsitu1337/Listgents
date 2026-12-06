"""Languages for the public landing page (the app itself stays in English for now).

Same ten languages as FairQuote. English lives at /, the others at /es/, /zh/ and so on, so each has its own URL
for search engines (with hreflang links between them). Text is looked up by its English wording in
locales/landing.json; anything missing falls back to English.

Picking a language sets the lg_lang cookie. A first visit to / with no cookie goes to the visitor's browser
language when we have it.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

LOCALES = Path(__file__).resolve().parent.parent / "locales"
COOKIE = "lg_lang"

# code, name in its own language, <html lang>, text direction
LANGS = [
    ("en", "English", "en", "ltr"),
    ("es", "Español", "es", "ltr"),
    ("zh", "中文(简体)", "zh-Hans", "ltr"),
    ("tl", "Tagalog", "fil", "ltr"),
    ("vi", "Tiếng Việt", "vi", "ltr"),
    ("ar", "العربية", "ar", "rtl"),
    ("fr", "Français", "fr", "ltr"),
    ("ko", "한국어", "ko", "ltr"),
    ("ru", "Русский", "ru", "ltr"),
    ("ht", "Kreyòl ayisyen", "ht", "ltr"),
]
CODES = [c for c, *_ in LANGS]
BY_CODE = {c: {"code": c, "name": n, "html": h, "dir": d} for c, n, h, d in LANGS}
OG_LOCALE = {"en": "en_US", "es": "es_US", "zh": "zh_CN", "tl": "fil_PH", "vi": "vi_VN", "ar": "ar_AR",
             "fr": "fr_FR", "ko": "ko_KR", "ru": "ru_RU", "ht": "ht_HT"}


@lru_cache(maxsize=1)
def strings() -> dict[str, dict[str, str]]:
    return json.loads((LOCALES / "landing.json").read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def flags() -> dict[str, str]:
    return json.loads((LOCALES / "flags.json").read_text(encoding="utf-8"))


def translator(code: str):
    table = strings()

    def _(text: str) -> str:
        if code == "en":
            return text
        return (table.get(text) or {}).get(code) or text
    return _


def path_for(code: str) -> str:
    return "/" if code == "en" else f"/{code}/"


def from_header(accept_language: str) -> str | None:
    """The first language in Accept-Language that we have (en counts, so English browsers stay on /)."""
    for part in (accept_language or "").split(","):
        tag = part.split(";")[0].strip().lower()
        if not tag:
            continue
        if tag.startswith("fil"):
            return "tl"
        base = tag.split("-")[0]
        if base in BY_CODE:
            return base
    return None


def context(code: str, site: str) -> dict:
    """What landing.html needs to render in this language."""
    return {"lang": BY_CODE[code], "langs": [BY_CODE[c] for c in CODES], "_": translator(code),
            "flags": flags(), "path_for": path_for, "og_locale": OG_LOCALE[code],
            "alternates": [(BY_CODE[c]["html"], site + path_for(c)) for c in CODES]}
