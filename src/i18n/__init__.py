"""Chimey 国际化（i18n）公共入口。"""

from src.i18n.constants import (
    DEFAULT_FALLBACK_LOCALE,
    GLOBAL_LANGUAGE_CHOICES,
    LOCALE_DISPLAY_NAMES,
    LOCALE_EN,
    LOCALE_ZH_CN,
    SUPPORTED_LOCALES,
)
from src.i18n.loader import clear_catalog_cache, get_locales_root, load_locale_catalog, t
from src.i18n.resolver import (
    detect_locale_from_client_code,
    extract_telegram_language_code,
    get_locale_display_name,
    normalize_locale,
    parse_accept_language,
    resolve_admin_locale,
    resolve_chat_locale,
    resolve_global_locale,
    resolve_http_locale,
    resolve_user_locale,
)

__all__ = [
    "DEFAULT_FALLBACK_LOCALE",
    "GLOBAL_LANGUAGE_CHOICES",
    "LOCALE_DISPLAY_NAMES",
    "LOCALE_EN",
    "LOCALE_ZH_CN",
    "SUPPORTED_LOCALES",
    "clear_catalog_cache",
    "detect_locale_from_client_code",
    "extract_telegram_language_code",
    "get_locale_display_name",
    "get_locales_root",
    "load_locale_catalog",
    "normalize_locale",
    "parse_accept_language",
    "resolve_admin_locale",
    "resolve_chat_locale",
    "resolve_global_locale",
    "resolve_http_locale",
    "resolve_user_locale",
    "t",
]
