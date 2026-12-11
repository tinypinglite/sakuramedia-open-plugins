"""Load bundled plugin translations for static and runtime text."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from .plugin_paths import plugin_root

_LOCALES = ("zh-CN", "en")
_DIR = plugin_root() / "i18n"
_logger = logging.getLogger(__name__)


def _load_catalog(path: Path) -> dict[str, str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        _logger.warning("plugin i18n catalog missing: %s", path)
        return {}
    except (OSError, json.JSONDecodeError):
        _logger.exception("plugin i18n catalog invalid: %s", path)
        return {}
    if not isinstance(data, dict):
        _logger.error("plugin i18n catalog root must be an object: %s", path)
        return {}
    return {
        key: value
        for key, value in data.items()
        if isinstance(key, str) and isinstance(value, str)
    }


_CATALOGS = {
    locale: _load_catalog(_DIR / f"{locale}.json")
    for locale in _LOCALES
}


def text_map(key: str) -> dict[str, str]:
    """Return only the locales that actually define ``key``."""
    return {
        locale: _CATALOGS[locale][key]
        for locale in _LOCALES
        if key in _CATALOGS.get(locale, {})
    }


def text(key: str, locale: str = "zh-CN", default: str | None = None) -> str:
    """Return the best available source text; never fail on a missing key."""
    for candidate in (locale, "zh-CN", "en"):
        value = _CATALOGS.get(candidate, {}).get(key)
        if value is not None:
            return value
    return default if default is not None else key


def runtime_text(i18n: Any, key: str, **params: Any) -> str:
    """Render runtime text in the host's current language."""
    default = text(key)
    if params:
        default = default.format(**params)
    if i18n is None:
        return default
    return i18n.t(key, default=default, **params)
