# app/core/languages.py

"""
Application message localization helpers.

Language codes follow the same rules as run/run_program.py and run/env.txt:
supported codes are 'en', 'uk', 'de', and 'ru' (fallback is 'en').
Dictionaries are stored separately in app/core/translations.py.
"""

import os
from typing import Any, Dict, List, Optional, Tuple

from app.core.translations import LANGUAGE_LABELS, MESSAGES

SUPPORTED_LANGUAGES: Tuple[str, ...] = ("en", "uk", "de", "ru")
DEFAULT_LANGUAGE: str = "en"


def normalize_language(value: Optional[str]) -> str:
    """
    Normalize a language code to 'en', 'uk', 'de', or 'ru'.

    Examples: 'ru_RU.UTF-8', 'ru_RU:ru', and 'RU' become 'ru'; 'uk' becomes 'uk';
    any unknown or empty value falls back to DEFAULT_LANGUAGE ('en').
    """
    code = str(value or "").split(":")[0].strip().lower()[:2]
    if code == "uk":
        code = "uk"
    return code if code in SUPPORTED_LANGUAGES else DEFAULT_LANGUAGE


def detect_language() -> str:
    """Detect initial language from the APP_LANGUAGE environment variable."""
    return normalize_language(os.environ.get("APP_LANGUAGE", ""))


CURRENT_LANGUAGE: str = detect_language()


def get_current_language() -> str:
    """Return the active UI language code ('en', 'uk', 'de', or 'ru')."""
    return CURRENT_LANGUAGE


def set_current_language(value: Optional[str]) -> str:
    """Update the active UI language code in memory and return the normalized code."""
    global CURRENT_LANGUAGE
    CURRENT_LANGUAGE = normalize_language(value)
    return CURRENT_LANGUAGE


def get_language_label(lang: Optional[str] = None) -> str:
    """Return display label with flag for a language code (e.g. '🇬🇧 EN')."""
    code = normalize_language(lang) if lang is not None else CURRENT_LANGUAGE
    return LANGUAGE_LABELS.get(code, code.upper())


def get_language_options() -> List[Dict[str, str]]:
    """Return ordered list of {'code', 'label'} dicts for language selectors."""
    return [
        {"code": code, "label": LANGUAGE_LABELS.get(code, code.upper())}
        for code in SUPPORTED_LANGUAGES
    ]


def t(key: str, lang: Optional[str] = None, **params: Any) -> str:
    """
    Return a localized message by key with optional format parameters.

    Falls back to DEFAULT_LANGUAGE ('en'), and then to the raw key if missing.
    """
    target_lang = normalize_language(lang) if lang is not None else CURRENT_LANGUAGE
    template = MESSAGES.get(target_lang, {}).get(key) or MESSAGES.get(
        DEFAULT_LANGUAGE, {}
    ).get(key, key)
    if not params:
        return template
    try:
        return template.format(**params)
    except Exception:
        return template
