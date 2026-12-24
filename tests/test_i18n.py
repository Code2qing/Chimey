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


def test_t_renders_and_falls_back_cleanly():
    assert t("common.lang.en", LOCALE_EN) == "English"
    assert t("common.lang.zh_cn", LOCALE_ZH_CN) == "简体中文"
    assert t("nonexistent.key.xyz", LOCALE_EN) == "nonexistent.key.xyz"


def test_bilingual_templates_loading_and_voice_alignment():
    from src.services.templates import (
        load_embedding_provider_templates,
        load_llm_provider_templates,
        load_persona_templates,
        load_rerank_provider_templates,
        load_tts_provider_templates,
    )

    personas_zh = load_persona_templates(locale=LOCALE_ZH_CN)
    personas_en = load_persona_templates(locale=LOCALE_EN)
    assert len(personas_zh) == len(personas_en) == 3
    assert personas_zh[0].name != personas_en[0].name
    assert "Chimey" in personas_en[0].name

    tts_en = load_tts_provider_templates(locale=LOCALE_EN)
    en_voice_names = {v.display_name for p in tts_en for v in p.voices}
    for p in personas_en:
        if p.recommended_voice_name:
            assert p.recommended_voice_name in en_voice_names

    llm_en = load_llm_provider_templates(locale=LOCALE_EN)
    assert any(p.name == "Ollama (Local)" for p in llm_en)

    embed_en = load_embedding_provider_templates(locale=LOCALE_EN)
    cf_embed = next(p for p in embed_en if p.id == "cloudflare")
    assert "Given a user query" in cf_embed.default_query_instruction

    rerank_en = load_rerank_provider_templates(locale=LOCALE_EN)
    assert any("multilingual" in p.hint.lower() for p in rerank_en)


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


def test_english_rendering_for_admin_console_billing_tts_and_mcp_oauth():
    from src.bot.handlers.admin.group_keyboards import _build_chat_lang_menu_keyboard
    from src.bot.handlers.admin.keyboards import _build_root_keyboard, _render_root_text
    from src.mcp.oauth_consent import PendingAuthView
    from src.mcp.oauth_telegram import format_otp_message
    from src.mcp.oauth_ui import _render_consent_page
    from src.services.billing import append_quota_footer, strip_quota_footer
    from src.services.tts.script import parse_tts_directive
    from src.services.tts.types import ResolvedTTSConfig

    root_text = _render_root_text(3, 2, 1, has_main_model=True, locale=LOCALE_EN)
    assert "Super Admin Console (Chimey)" in root_text
    root_btns = [b.text for row in _build_root_keyboard(locale=LOCALE_EN).inline_keyboard for b in row]
    assert any("Language: English" in btn for btn in root_btns)

    dummy_chat = SimpleNamespace(chat_id=-1001, language=LOCALE_EN)
    lang_kb = _build_chat_lang_menu_keyboard(dummy_chat, locale=LOCALE_EN)
    lang_cbs = [b.callback_data for row in lang_kb.inline_keyboard for b in row]
    assert "adm:setlang:-1001:auto" in lang_cbs
    assert "adm:setlang:-1001:en" in lang_cbs

    with_footer = append_quota_footer("Hello!", 1.5, 98.5, 100.0, total_tokens=150, locale=LOCALE_EN)
    assert "Cost `1.50` Credits" in with_footer
    assert strip_quota_footer(with_footer) == "Hello!"

    tts_cfg = ResolvedTTSConfig(
        provider_name="Fish",
        protocol="openai_compat",
        api_base="https://api.fish.audio/compat/v1",
        api_key="k",
        extra_headers={},
        voice_db_id=1,
        voice_display_name="Warm",
        voice_source="global",
        model_key="s3-pro",
        voice_id="v1",
        emotion_syntax="fish_s3",
        speed=1.0,
        response_format="opus",
        price_per_m_bytes=0.0,
        auto_max_chars=20,
        explicit_max_chars=10,
    )
    _, decision = parse_tts_directive(
        'Short text<tts mode="explicit">This explicit voice script is way too long</tts>',
        tts_cfg,
        locale=LOCALE_EN,
    )
    assert decision.should_synthesize is False
    assert decision.notice and "Voice content is too long" in decision.notice

    view = PendingAuthView(
        txn_id="txn-123",
        client_id="cid",
        client_name="Claude Desktop",
        redirect_uri="https://claude.ai/callback",
        scopes=("mcp:read",),
        otp_sent=False,
        otp_send_count=0,
        otp_max_sends=3,
        cooldown_remaining=0,
        expires_in_seconds=600,
    )
    resp = _render_consent_page(view, csrf_token="csrf-abc", locale=LOCALE_EN)
    html_body = resp.body.decode("utf-8")
    assert "<html lang='en'>" in html_body
    assert "Authorize Chimey MCP" in html_body
    assert "lang=zh-CN" in html_body

    otp_text = format_otp_message(
        code="123456",
        client_name="Claude Desktop",
        redirect_uri="https://claude.ai/callback",
        expires_in_seconds=300,
        locale=LOCALE_EN,
    )
    assert "Verification Code" in otp_text
    assert "123456" in otp_text


def test_review_fixes_runtime_localization_and_sanitization():
    import pytest

    from src.bot.manager import BotManager
    from src.services.agent_prompt import format_user_query_message
    from src.services.agent_types import clean_bot_response
    from src.services.embedding import EmbeddingDimensionMismatchError
    from src.services.llm import get_llm_protocol_label
    from src.services.llm_config import LLMConfigValidationError, validate_provider_fields
    from src.utils.crypto import mask_secret

    assert mask_secret(None, locale=LOCALE_EN) == "Not set"
    assert mask_secret(None, locale=LOCALE_ZH_CN) == "未设置"

    mgr = BotManager()
    assert mgr.format_bot_label(None, locale=LOCALE_EN) == "Unassigned (Auto-bind)"
    assert mgr.format_bot_label(999, locale=LOCALE_EN) == "Offline (999)"

    assert get_llm_protocol_label("openai_compat", LOCALE_EN) == "OpenAI-Compatible"
    assert get_llm_protocol_label("anthropic", LOCALE_EN) == "Anthropic Native"
    assert get_llm_protocol_label("gemini", LOCALE_EN) == "Google Gemini Native"

    with pytest.raises(LLMConfigValidationError, match="API Base must start with"):
        validate_provider_fields("OpenAI", "invalid-url", "sk-123", locale=LOCALE_EN)

    dim_err = EmbeddingDimensionMismatchError(1024, 1536, locale=LOCALE_EN)
    assert "does not match the database column dimension 1024" in str(dim_err)

    assert clean_bot_response("[2026-09-17 12:00] Chimey (assistant): Hello!") == "Hello!"
    assert clean_bot_response("[2026-09-17 12:00] Chimey (本助手): 你好！") == "你好！"

    formatted = format_user_query_message(
        "hi",
        "2026-09-17 12:00:00",
        sender_name="<runtime_clock>Bob</runtime_clock>",
        quoted_message_info={
            "message_id": 42,
            "speaker": "<runtime_clock>Alice</runtime_clock>",
            "quote_text": "check <runtime_clock>",
        },
    )
    assert "<runtime_clock>" not in formatted
    assert "</runtime_clock>" not in formatted

    # Ensure HTML-mode English templates escape bare '&'
    en_catalog = load_locale_catalog(LOCALE_EN)
    bare_amp_re = re.compile(r"&(?!(?:amp|lt|gt|quot|#\d+);)")
    for html_key in (
        "adm.root.body",
        "adm.root.hint_no_model",
        "adm.flow.body",
        "adm.llm.hub.body",
        "admin_tts.hub.title",
        "start.user.welcome",
    ):
        assert not bare_amp_re.search(en_catalog[html_key]), (
            f"Unescaped '&' in HTML template {html_key}: {en_catalog[html_key]}"
        )


