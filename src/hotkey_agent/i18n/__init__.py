"""Tiny i18n layer: t(key, **kwargs) over per-language STRINGS dicts."""

from __future__ import annotations

import importlib
import logging

log = logging.getLogger(__name__)

DEFAULT_LANGUAGE = "uk"
AVAILABLE_LANGUAGES = ("uk",)

_current: str = DEFAULT_LANGUAGE
_strings: dict[str, str] | None = None
_missing_logged: set[str] = set()


def _load(code: str) -> dict[str, str]:
    module = importlib.import_module(f"hotkey_agent.i18n.{code}")
    return module.STRINGS


def set_language(code: str) -> None:
    """Select the UI language; unknown codes fall back to Ukrainian."""
    global _current, _strings
    if code not in AVAILABLE_LANGUAGES:
        log.warning("i18n: unknown language %r, using %s", code, DEFAULT_LANGUAGE)
        code = DEFAULT_LANGUAGE
    _current = code
    _strings = _load(code)
    _missing_logged.clear()


def get_language() -> str:
    return _current


def t(key: str, **kwargs: object) -> str:
    global _strings
    if _strings is None:
        _strings = _load(_current)
    template = _strings.get(key)
    if template is None:
        if key not in _missing_logged:
            _missing_logged.add(key)
            log.warning("i18n: missing key %r", key)
        return key
    if not kwargs:
        return template
    try:
        return template.format(**kwargs)
    except (KeyError, IndexError, ValueError):
        log.warning("i18n: bad format arguments for %r", key)
        return template
