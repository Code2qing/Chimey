"""JSON 词条加载、缓存与文案格式化引擎。"""

from __future__ import annotations

import json
import logging
from functools import lru_cache
from pathlib import Path
from typing import Any

from src.i18n.constants import DEFAULT_FALLBACK_LOCALE, LOCALE_DIR_NAMES

logger = logging.getLogger("chimey.i18n")

_LOCALES_ROOT = Path(__file__).resolve().parent / "locales"


def get_locales_root() -> Path:
    """返回词条根目录路径。"""
    return _LOCALES_ROOT


@lru_cache(maxsize=16)
def load_locale_catalog(locale: str) -> dict[str, str]:
    """加载并合并指定语言目录下的全部 JSON 词条文件。"""
    dir_name = LOCALE_DIR_NAMES.get(locale)
    if not dir_name:
        return {}
    locale_dir = _LOCALES_ROOT / dir_name
    if not locale_dir.is_dir():
        return {}

    merged: dict[str, str] = {}
    for path in sorted(locale_dir.glob("*.json")):
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            raise ValueError(f"Locale file {path} must contain a JSON object")
        for key, value in data.items():
            if key in merged:
                raise ValueError(f"Duplicate i18n key '{key}' in {path}")
            if not isinstance(value, str):
                raise ValueError(f"Locale key '{key}' in {path} must map to a string")
            merged[key] = value
    return merged


def clear_catalog_cache() -> None:
    """清空词条加载缓存（供测试热重载使用）。"""
    load_locale_catalog.cache_clear()


def _lookup_template(key: str, locale: str) -> str:
    catalog = load_locale_catalog(locale)
    if key in catalog:
        return catalog[key]
    if locale != DEFAULT_FALLBACK_LOCALE:
        fallback = load_locale_catalog(DEFAULT_FALLBACK_LOCALE)
        if key in fallback:
            return fallback[key]
    return key


def t(key: str, /, locale: str | None = None, **kwargs: Any) -> str:
    """按语言与词条键渲染文案，支持关键字参数格式化与安全回退。"""
    from src.i18n.resolver import normalize_locale, resolve_global_locale

    target = normalize_locale(locale) if locale else resolve_global_locale()
    effective_locale = target or DEFAULT_FALLBACK_LOCALE
    template = _lookup_template(key, effective_locale)
    if not kwargs:
        return template
    try:
        return template.format(**kwargs)
    except (KeyError, ValueError, IndexError) as exc:
        logger.warning("Failed to format i18n key '%s' (%s): %s", key, effective_locale, exc)
        return template
