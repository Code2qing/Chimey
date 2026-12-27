"""国际化核心引擎、多层级语言解析优先级与词条完整性测试。"""

import re
from types import SimpleNamespace
from unittest.mock import MagicMock

from src.config import settings
from src.i18n import (
    LOCALE_EN,
    LOCALE_ZH_CN,
    SUPPORTED_LOCALES,
    detect_locale_from_client_code,
    extract_telegram_language_code,
    load_locale_catalog,
    normalize_locale,
    parse_accept_language,
    resolve_admin_locale,
    resolve_chat_locale,
    resolve_global_locale,
    resolve_http_locale,
    resolve_user_locale,
    t,
)
from src.services.global_config import GlobalConfigStore

_PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z0-9_]+)(?:[!:][^}]*)?\}")


def _extract_placeholders(template: str) -> set[str]:
    cleaned = template.replace("{{", "").replace("}}", "")
    return set(_PLACEHOLDER_RE.findall(cleaned))


def test_normalize_and_client_detection():
    assert normalize_locale("zh-CN") == LOCALE_ZH_CN
    assert normalize_locale("zh_hans") == LOCALE_ZH_CN
    assert normalize_locale("zh-TW") == LOCALE_ZH_CN
    assert normalize_locale("en") == LOCALE_EN
    assert normalize_locale("en-US") == LOCALE_EN
    assert normalize_locale("auto") is None
    assert normalize_locale("") is None
    assert normalize_locale("ja") is None

    assert detect_locale_from_client_code("zh-hans") == LOCALE_ZH_CN
    assert detect_locale_from_client_code("en-GB") == LOCALE_EN
    assert detect_locale_from_client_code("fr") == LOCALE_EN
    assert detect_locale_from_client_code(None) is None


def test_parse_accept_language():
    assert parse_accept_language("en-US,en;q=0.9,zh-CN;q=0.8") == LOCALE_EN
    assert parse_accept_language("zh-CN,zh;q=0.9,en;q=0.8") == LOCALE_ZH_CN
    assert parse_accept_language("fr-FR;q=0.5,zh-CN;q=0.9") == LOCALE_ZH_CN
    assert parse_accept_language("de-DE,de;q=0.9") == LOCALE_EN
    assert parse_accept_language("") is None
    assert parse_accept_language(None) is None


def test_extract_telegram_language_code_ignores_magicmock():
    mock_event = MagicMock()
    mock_event.from_user = MagicMock(id=123)
    assert extract_telegram_language_code(mock_event) is None

    real_event = SimpleNamespace(from_user=SimpleNamespace(id=123, language_code="en-US"))
    assert extract_telegram_language_code(real_event) == "en-US"


def test_locale_resolution_priority_chain(monkeypatch):
    store = GlobalConfigStore()
    monkeypatch.setattr(settings, "DEFAULT_LANGUAGE", None)

    # 1. 无任何配置与客户端语境时兜底 zh-CN（保护存量用户与既有单测）
    assert resolve_global_locale(config_store=store) == LOCALE_ZH_CN

    # 2. DB 为 auto 且无 .env 种子时，按客户端 language_code 自动适配
    assert resolve_global_locale(client_language_code="en", config_store=store) == LOCALE_EN
    assert resolve_global_locale(client_language_code="zh-hans", config_store=store) == LOCALE_ZH_CN

    # 3. .env DEFAULT_LANGUAGE 种子优先于客户端检测
    monkeypatch.setattr(settings, "DEFAULT_LANGUAGE", "en")
    assert resolve_global_locale(client_language_code="zh-CN", config_store=store) == LOCALE_EN

    # 4. DB 显式配置优先于 .env 种子与客户端检测
    store.override_for_test(default_language="zh-cn")
    assert resolve_global_locale(client_language_code="en", config_store=store) == LOCALE_ZH_CN

    # 5. 群级覆写优先于全局配置
    assert resolve_chat_locale("en", config_store=store) == LOCALE_EN
    assert resolve_chat_locale(None, config_store=store) == LOCALE_ZH_CN

    # 6. 普通私聊用户优先使用自身 Telegram language_code
    en_msg = SimpleNamespace(from_user=SimpleNamespace(language_code="en"))
    assert resolve_user_locale(en_msg, config_store=store) == LOCALE_EN
    assert resolve_admin_locale(en_msg, config_store=store) == LOCALE_ZH_CN

    # 7. HTTP 网页语言优先级：query > cookie > Accept-Language > global
    assert (
        resolve_http_locale(
            query_lang="en",
            cookie_lang="zh-CN",
            accept_language="zh-CN",
            config_store=store,
        )
        == LOCALE_EN
    )
    assert (
        resolve_http_locale(
            cookie_lang="en",
            accept_language="zh-CN",
            config_store=store,
        )
        == LOCALE_EN
    )
    assert resolve_http_locale(accept_language="en-US", config_store=store) == LOCALE_EN
    assert resolve_http_locale(config_store=store) == LOCALE_ZH_CN


def test_catalog_parity_and_placeholders():
    """强制校验全部支持语言的词条键集合与格式化占位符 100% 一致。"""
    base_catalog = load_locale_catalog(LOCALE_ZH_CN)
    assert base_catalog, "zh-CN catalog must not be empty"

    for locale in SUPPORTED_LOCALES:
        catalog = load_locale_catalog(locale)
        assert set(catalog.keys()) == set(base_catalog.keys()), (
            f"Locale {locale} keys mismatch: "
            f"missing={sorted(set(base_catalog) - set(catalog))}, "
            f"extra={sorted(set(catalog) - set(base_catalog))}"
        )
        for key, value in catalog.items():
            assert value.strip(), f"Empty translation for {locale}:{key}"
            assert _extract_placeholders(value) == _extract_placeholders(base_catalog[key]), (
                f"Placeholder mismatch for {locale}:{key}"
            )

    assert t("nonexistent.key.xyz", LOCALE_EN) == "nonexistent.key.xyz"


def test_bilingual_templates_voice_alignment():
    from src.services.templates import load_persona_templates, load_tts_provider_templates

    for locale in SUPPORTED_LOCALES:
        personas = load_persona_templates(locale=locale)
        tts_providers = load_tts_provider_templates(locale=locale)
        voice_names = {v.display_name for p in tts_providers for v in p.voices}
        assert personas
        for persona in personas:
            if persona.recommended_voice_name:
                assert persona.recommended_voice_name in voice_names


def test_bilingual_heuristics_and_prompt_language_context():
    from src.bot.handlers.chat_helpers import NEGATIVE_FEEDBACK_PATTERN
    from src.services.agent_prompt import build_agent_system_prompt
    from src.services.proactive.radar import DEFAULT_UTILITY_KEYWORDS_REGEX

    for phrase in ("闭嘴", "别吵", "shut up", "be quiet", "stop talking", "nobody asked"):
        assert NEGATIVE_FEEDBACK_PATTERN.search(phrase), f"Expected negative match: {phrase}"

    utility_re = re.compile(DEFAULT_UTILITY_KEYWORDS_REGEX, re.IGNORECASE)
    for phrase in (
        "谁还记得上次推荐的工具",
        "who remembers that restaurant link?",
        "anyone know how to fix this error?",
        "any recommendations for a note app?",
    ):
        assert utility_re.search(phrase), f"Expected utility match: {phrase}"

    sys_en = build_agent_system_prompt(
        "Chimey", "Global Dev", -1001, "UTC", chat_language=LOCALE_EN
    )
    assert "Preferred group language: English (en)" in sys_en


def test_html_locale_templates_escape_bare_ampersands():
    """防止英文 HTML 模板出现未转义的裸 '&' 导致 Telegram HTML 解析报错。"""
    en_catalog = load_locale_catalog(LOCALE_EN)
    bare_amp_re = re.compile(r"&(?!(?:amp|lt|gt|quot|#\d+);)")
    for html_key in (
        "adm.root.body",
        "adm.root.hint_no_model",
        "adm.flow.body",
        "adm.llm.hub.body",
        "admin_tts.hub.title",
        "start.user.welcome",
        "umem.dm.header",
        "umem.dm.empty",
        "umem.dm.confirm_clear_text",
    ):
        assert not bare_amp_re.search(en_catalog[html_key]), (
            f"Unescaped '&' in HTML template {html_key}: {en_catalog[html_key]}"
        )


