"""多层级语言解析与优先级仲裁（全局配置 / 群覆写 / .env 种子 / 客户端自动检测）。"""

from __future__ import annotations

from typing import Any

from src.i18n.constants import (
    DEFAULT_FALLBACK_LOCALE,
    LOCALE_DISPLAY_NAMES,
    LOCALE_EN,
    LOCALE_ZH_CN,
)


def normalize_locale(raw: str | None) -> str | None:
    """将常见语言标签规范化为内部支持的语言代码（zh-CN / en），无法识别返回 None。"""
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip().lower().replace("_", "-")
    if not cleaned or cleaned == "auto":
        return None
    if cleaned == "zh" or cleaned.startswith("zh-"):
        return LOCALE_ZH_CN
    if cleaned == "en" or cleaned.startswith("en-"):
        return LOCALE_EN
    return None


def detect_locale_from_client_code(language_code: str | None) -> str | None:
    """根据客户端语言标签（如 Telegram language_code）推断支持语言。

    规则：中文系标签返回 `zh-CN`，其余非空语言标签统一回退 `en`，空值返回 None。
    """
    if not isinstance(language_code, str):
        return None
    cleaned = language_code.strip()
    if not cleaned:
        return None
    exact = normalize_locale(cleaned)
    return exact if exact is not None else LOCALE_EN


def parse_accept_language(header: str | None) -> str | None:
    """解析 HTTP Accept-Language 请求头，按 q 权重降序匹配支持语言。"""
    if not isinstance(header, str) or not header.strip():
        return None
    candidates: list[tuple[float, int, str]] = []
    for idx, part in enumerate(header.split(",")):
        token = part.strip()
        if not token:
            continue
        segments = [seg.strip() for seg in token.split(";")]
        lang_tag = segments[0]
        if not lang_tag or lang_tag == "*":
            continue
        weight = _parse_q_weight(segments[1:])
        if weight > 0.0:
            candidates.append((weight, -idx, lang_tag))
    if not candidates:
        return None
    candidates.sort(reverse=True)
    for _, _, tag in candidates:
        matched = normalize_locale(tag)
        if matched is not None:
            return matched
    return detect_locale_from_client_code(candidates[0][2])


def _parse_q_weight(params: list[str]) -> float:
    for param in params:
        if param.lower().startswith("q="):
            try:
                return max(0.0, min(1.0, float(param[2:].strip())))
            except ValueError:
                return 0.0
    return 1.0


def extract_telegram_language_code(obj: Any) -> str | None:
    """从 aiogram Update/Message/CallbackQuery/User 中安全提取字符串 language_code。"""
    if obj is None:
        return None
    if isinstance(obj, str):
        return obj.strip() or None
    user = getattr(obj, "from_user", obj)
    raw = getattr(user, "language_code", None)
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def _get_configured_global_language(config_store: Any | None = None) -> str | None:
    if config_store is not None:
        snap = config_store.get()
    else:
        from src.services.global_config import get_global_config

        snap = get_global_config()
    return normalize_locale(getattr(snap, "default_language", None))


def _get_env_bootstrap_language() -> str | None:
    from src.config import settings

    return normalize_locale(getattr(settings, "DEFAULT_LANGUAGE", None))


def resolve_global_locale(
    *,
    client_language_code: str | None = None,
    config_store: Any | None = None,
) -> str:
    """解析实例级生效语言：DB 显式配置 > .env 初始种子 > 客户端自动适配 > zh-CN 兜底。"""
    configured = _get_configured_global_language(config_store=config_store)
    if configured is not None:
        return configured
    env_seed = _get_env_bootstrap_language()
    if env_seed is not None:
        return env_seed
    detected = detect_locale_from_client_code(client_language_code)
    if detected is not None:
        return detected
    return DEFAULT_FALLBACK_LOCALE


def resolve_admin_locale(
    event_or_user: Any = None,
    *,
    config_store: Any | None = None,
) -> str:
    """解析超级管理员私聊控制台的生效语言。"""
    client_code = extract_telegram_language_code(event_or_user)
    return resolve_global_locale(client_language_code=client_code, config_store=config_store)


def resolve_chat_locale(
    chat_language: str | None = None,
    *,
    client_language_code: str | None = None,
    config_store: Any | None = None,
) -> str:
    """解析群聊生效语言：群级覆写优先，未配置时回退全局默认解析链。"""
    override = normalize_locale(chat_language)
    if override is not None:
        return override
    return resolve_global_locale(
        client_language_code=client_language_code,
        config_store=config_store,
    )


def resolve_user_locale(
    event_or_user: Any = None,
    *,
    config_store: Any | None = None,
) -> str:
    """解析普通用户私聊语言：优先 Telegram language_code，缺失时回退全局语言。"""
    detected = detect_locale_from_client_code(extract_telegram_language_code(event_or_user))
    if detected is not None:
        return detected
    return resolve_global_locale(config_store=config_store)


def resolve_http_locale(
    *,
    query_lang: str | None = None,
    cookie_lang: str | None = None,
    accept_language: str | None = None,
    config_store: Any | None = None,
) -> str:
    """解析 Web 页面语言：显式 query > Cookie > Accept-Language > 全局语言。"""
    for raw in (query_lang, cookie_lang):
        explicit = normalize_locale(raw)
        if explicit is not None:
            return explicit
    from_header = parse_accept_language(accept_language)
    if from_header is not None:
        return from_header
    return resolve_global_locale(config_store=config_store)


def get_locale_display_name(locale: str | None) -> str:
    """返回语言的本地化自称（简体中文 / English）。"""
    normalized = normalize_locale(locale) or DEFAULT_FALLBACK_LOCALE
    return LOCALE_DISPLAY_NAMES.get(normalized, normalized)
