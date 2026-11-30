# app/core/languages.py

"""
Application message localization dictionary and language helpers.

Language codes follow the same rules as run/run_program.py and run/env.txt:
supported codes are 'ru', 'uk', 'de', and 'en' (fallback is 'en').
"""

import os
from typing import Any, Dict, Optional, Tuple

SUPPORTED_LANGUAGES: Tuple[str, ...] = ("ru", "uk", "de", "en")
DEFAULT_LANGUAGE: str = "en"


def normalize_language(value: Optional[str]) -> str:
    """
    Normalize a language code to 'ru', 'uk', 'de', or 'en'.

    Examples: 'ru_RU.UTF-8', 'ru_RU:ru', and 'RU' become 'ru'; 'ua' becomes 'uk';
    any unknown or empty value falls back to DEFAULT_LANGUAGE ('en').
    """
    code = str(value or "").split(":")[0].strip().lower()[:2]
    if code == "ua":
        code = "uk"
    return code if code in SUPPORTED_LANGUAGES else DEFAULT_LANGUAGE


def detect_language() -> str:
    """Detect initial language from the APP_LANGUAGE environment variable."""
    return normalize_language(os.environ.get("APP_LANGUAGE", ""))


CURRENT_LANGUAGE: str = detect_language()

# Message dictionary grouped by language code.
# Add message keys per language here (e.g. "key": "Text with {param}").
# Missing keys automatically fall back to English ('en'), then to the key itself.
MESSAGES: Dict[str, Dict[str, str]] = {
    "en": {},
    "ru": {},
    "uk": {},
    "de": {},
}


def t(key: str, lang: Optional[str] = None, **params: Any) -> str:
    """
    Return a localized message by key with optional format parameters.

    Falls back to DEFAULT_LANGUAGE ('en'), and then to the raw key if missing.
    """
    target_lang = normalize_language(lang) if lang is not None else CURRENT_LANGUAGE
    template = MESSAGES.get(target_lang, {}).get(key) or MESSAGES.get(
        DEFAULT_LANGUAGE, {}
    ).get(key, key)
    return template.format(**params) if params else template
