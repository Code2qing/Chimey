"""按群独立 LLM 配置：加密、字段校验、解析、key 失效策略。"""

from unittest.mock import AsyncMock, MagicMock, patch

import litellm
import pytest
from cryptography.fernet import Fernet

from src.bot.handlers.admin.llmconfig import _merge_config, _parse_llm_field_value
from src.config import settings
from src.db.models import ChatLLMConfig
from src.db.repositories.chat import ChatRepository
from src.services.llm_config import (
    LLMConfigError,
    LLMConfigValidationError,
    decrypt_api_key,
    encrypt_api_key,
    mask_api_key,
    normalize_model_name,
    resolve_chat_llm_config,
    validate_llm_config_fields,
)

TEST_KEY = Fernet.generate_key().decode()


@pytest.fixture
def enc_key(monkeypatch):
    monkeypatch.setattr(settings, "LLM_CONFIG_ENCRYPTION_KEY", TEST_KEY)
    return TEST_KEY


def _make_row(**overrides):
    params = {
        "chat_id": -100123,
        "model": "openai/deepseek-chat",
        "api_key_enc": encrypt_api_key("sk-test-main-key"),
        "api_base": "https://api.deepseek.com/v1",
        "reasoning_effort": None,
        "vision_mode": None,
        "vision_model": None,
        "vision_api_key_enc": None,
        "vision_api_base": None,
        "vision_timeout": None,
        "scorer_model": None,
        "scorer_api_key_enc": None,
        "scorer_api_base": None,
        "scorer_reasoning_effort": None,
    }
    params.update(overrides)
    return ChatLLMConfig(**params)


# ---------- 加密 ----------


def test_encrypt_decrypt_roundtrip(enc_key):
    enc = encrypt_api_key("sk-plain-key-123")
    assert enc != "sk-plain-key-123"
    assert decrypt_api_key(enc) == "sk-plain-key-123"


def test_encryption_key_whitespace_tolerated(monkeypatch):
    """key 首尾空白（复制粘贴常带换行）不应导致 Fernet 报错"""
    from src.services.llm_config import check_encryption_key

    monkeypatch.setattr(settings, "LLM_CONFIG_ENCRYPTION_KEY", f"  {TEST_KEY} \n")
    assert check_encryption_key() is None
    assert decrypt_api_key(encrypt_api_key("sk-x")) == "sk-x"


def test_check_encryption_key_reports_problem(monkeypatch):
    from src.services.llm_config import check_encryption_key

    monkeypatch.setattr(settings, "LLM_CONFIG_ENCRYPTION_KEY", "not-a-valid-key")
    assert "非法" in (check_encryption_key() or "")
    monkeypatch.setattr(settings, "LLM_CONFIG_ENCRYPTION_KEY", None)
    assert "未配置" in (check_encryption_key() or "")


def test_decrypt_missing_key_raises_llm_config_error(monkeypatch):
    """S1-1 回归：加密密钥缺失时解密抛 LLMConfigError（调用方只捕获它），不裸奔上浮"""
    monkeypatch.setattr(settings, "LLM_CONFIG_ENCRYPTION_KEY", None)
    with pytest.raises(LLMConfigError):
        decrypt_api_key("whatever")


def test_llm_menu_masks_scorer_key_in_draft():
    """C1 回归：草稿区的打分 Key 必须掩码，不能明文出现在按钮/正文"""
    from src.bot.handlers.admin.keyboards import (
        _build_llmmenu_keyboard,
        _render_llm_text,
    )

    secret = "sk-scorer-secret-key-12345"
    draft = {"scorer_api_key": secret, "model": "openai/x"}
    kb = _build_llmmenu_keyboard(-100123, draft)
    btn_texts = [btn.text for row in kb.inline_keyboard for btn in row]
    assert not any(secret in t for t in btn_texts)
    assert any("打分 Key" in t and "…" in t for t in btn_texts)
    text = _render_llm_text(None, draft)
    assert secret not in text


def test_decrypt_wrong_key_raises(enc_key, monkeypatch):
    enc = encrypt_api_key("sk-plain-key-123")
    monkeypatch.setattr(
        settings, "LLM_CONFIG_ENCRYPTION_KEY", Fernet.generate_key().decode()
    )
    with pytest.raises(LLMConfigError):
        decrypt_api_key(enc)


def test_encrypt_without_key_raises(monkeypatch):
    monkeypatch.setattr(settings, "LLM_CONFIG_ENCRYPTION_KEY", None)
    with pytest.raises(LLMConfigValidationError):
        encrypt_api_key("sk-x")


def test_mask_api_key():
    assert mask_api_key("sk-1234567890abcdef") == "sk-…cdef"
    assert mask_api_key("short") == "****"
    assert mask_api_key(None) == "未设置"
    assert mask_api_key("") == "未设置"


def test_normalize_model_name():
    assert (
        normalize_model_name("deepseek-chat", "https://api.deepseek.com/v1")
        == "openai/deepseek-chat"
    )
    assert (
        normalize_model_name("openai/deepseek-chat", "https://api.deepseek.com/v1")
        == "openai/deepseek-chat"
    )
    assert normalize_model_name("gemini-2.0-flash", None) == "gemini/gemini-2.0-flash"


# ---------- 保存时字段校验（1B 整套必填） ----------


def _valid_cfg():
    return {
        "model": "openai/deepseek-chat",
        "api_key": "sk-abc",
        "api_base": "https://api.deepseek.com/v1",
        "reasoning_effort": None,
        "vision_mode": None,
        "vision_model": None,
        "vision_api_key": None,
        "vision_api_base": None,
        "vision_timeout": None,
    }


def test_validate_ok():
    validate_llm_config_fields(_valid_cfg())


def test_validate_missing_required():
    for field in ("model", "api_key", "api_base"):
        cfg = _valid_cfg()
        cfg[field] = ""
        with pytest.raises(LLMConfigValidationError):
            validate_llm_config_fields(cfg)


def test_validate_bad_base_and_effort():
    cfg = _valid_cfg()
    cfg["api_base"] = "ftp://example.com"
    with pytest.raises(LLMConfigValidationError):
        validate_llm_config_fields(cfg)
    cfg = _valid_cfg()
    cfg["reasoning_effort"] = "ultra"
    with pytest.raises(LLMConfigValidationError):
        validate_llm_config_fields(cfg)


def test_validate_vision_all_or_nothing():
    cfg = _valid_cfg()
    cfg["vision_model"] = "openai/Qwen/Qwen2.5-VL-7B-Instruct"
    with pytest.raises(LLMConfigValidationError):
        validate_llm_config_fields(cfg)
    cfg = _valid_cfg()
    cfg["vision_api_key"] = "sk-v"
    with pytest.raises(LLMConfigValidationError):
        validate_llm_config_fields(cfg)
    cfg = _valid_cfg()
    cfg["vision_model"] = "openai/Qwen/Qwen2.5-VL-7B-Instruct"
    cfg["vision_api_key"] = "sk-v"
    with pytest.raises(LLMConfigValidationError):  # 缺 base
        validate_llm_config_fields(cfg)
    cfg["vision_api_base"] = "https://api.siliconflow.cn/v1"
    cfg["vision_mode"] = "adapter"
    validate_llm_config_fields(cfg)
    cfg["vision_mode"] = "bogus"
    with pytest.raises(LLMConfigValidationError):
        validate_llm_config_fields(cfg)


# ---------- 解析 ----------


@pytest.mark.asyncio
async def test_resolve_no_row_uses_global():
    repo = AsyncMock()
    repo.get_llm_config.return_value = None
    cfg = await resolve_chat_llm_config(AsyncMock(), -100123, repo)
    assert cfg.is_custom is False
    assert cfg.model == settings.LLM_MODEL
    assert cfg.api_base == settings.LLM_API_BASE
    assert cfg.vision is None


@pytest.mark.asyncio
async def test_resolve_mock_repo_guard():
    # 未配置 get_llm_config 的 mock 仓储：防御性视为无配置，不炸
    repo = AsyncMock()
    cfg = await resolve_chat_llm_config(AsyncMock(), -100123, repo)
    assert cfg.is_custom is False


@pytest.mark.asyncio
async def test_resolve_custom_row(enc_key):
    row = _make_row(
        model="deepseek-chat",  # 无前缀 + 有 base → 自动补 openai/
        reasoning_effort="medium",
        vision_mode="auto",
        vision_model="Qwen/Qwen2.5-VL-7B-Instruct",
        vision_api_key_enc=encrypt_api_key("sk-vision-key"),
        vision_api_base="https://api.siliconflow.cn/v1",
    )
    repo = AsyncMock()
    repo.get_llm_config.return_value = row
    cfg = await resolve_chat_llm_config(AsyncMock(), -100123, repo)
    assert cfg.is_custom is True
    assert cfg.model == "openai/deepseek-chat"
    assert cfg.api_key == "sk-test-main-key"
    assert cfg.api_base == "https://api.deepseek.com/v1"
    assert cfg.reasoning_effort == "medium"
    assert cfg.vision is not None
    assert cfg.vision.mode == "adapter"  # auto + vision_model → adapter
    assert cfg.vision.service.timeout == 30.0  # 继承全局超时


@pytest.mark.asyncio
async def test_resolve_row_without_vision(enc_key):
    row = _make_row()
    repo = AsyncMock()
    repo.get_llm_config.return_value = row
    cfg = await resolve_chat_llm_config(AsyncMock(), -100123, repo)
    assert cfg.is_custom is True
    assert cfg.vision is None


@pytest.mark.asyncio
async def test_resolve_decrypt_failure_raises(enc_key):
    row = _make_row(api_key_enc="not-a-valid-token")
    repo = AsyncMock()
    repo.get_llm_config.return_value = row
    with pytest.raises(LLMConfigError):
        await resolve_chat_llm_config(AsyncMock(), -100123, repo)


@pytest.mark.asyncio
async def test_resolve_incomplete_row_raises(enc_key):
    row = _make_row(model="")
    repo = AsyncMock()
    repo.get_llm_config.return_value = row
    with pytest.raises(LLMConfigError):
        await resolve_chat_llm_config(AsyncMock(), -100123, repo)


# ---------- 仓储 ----------


@pytest.mark.asyncio
async def test_llm_config_repository_crud(enc_key):
    repo = ChatRepository()
    mock_session = AsyncMock()
    row = _make_row()

    mock_session.execute.return_value = MagicMock(
        scalar_one_or_none=MagicMock(return_value=row)
    )
    got = await repo.get_llm_config(mock_session, -100123)
    assert got.chat_id == -100123

    mock_session.execute.return_value = MagicMock(
        scalar_one=MagicMock(return_value=row)
    )
    saved = await repo.upsert_llm_config(mock_session, -100123, model="openai/x")
    assert saved.chat_id == -100123

    deleted = await repo.delete_llm_config(mock_session, -100123)
    assert deleted is True
    mock_session.delete.assert_awaited_once()

    mock_session.execute.return_value = MagicMock(
        scalar_one_or_none=MagicMock(return_value=None)
    )
    assert await repo.delete_llm_config(mock_session, -100123) is False


# ---------- 面板字段解析 ----------


def test_parse_llm_field_value():
    ok, v = _parse_llm_field_value("model", "openai/gpt-4o")
    assert (ok, v) == (True, "openai/gpt-4o")
    ok, _ = _parse_llm_field_value("model", "-")
    assert ok is False  # 必填不可清除
    ok, v = _parse_llm_field_value("reasoning_effort", "-")
    assert (ok, v) == (True, None)
    ok, _ = _parse_llm_field_value("reasoning_effort", "ultra")
    assert ok is False
    ok, _ = _parse_llm_field_value("api_base", "example.com/v1")
    assert ok is False
    ok, v = _parse_llm_field_value("vision_timeout", "45")
    assert (ok, v) == (True, "45.0")
    ok, _ = _parse_llm_field_value("vision_timeout", "-5")
    assert ok is False


def test_merge_config_prefers_draft(enc_key):
    row = _make_row()
    draft = {"model": "openai/gpt-4o", "reasoning_effort": None}
    merged = _merge_config(row, draft)
    assert merged["model"] == "openai/gpt-4o"
    assert merged["reasoning_effort"] is None
    assert merged["api_key"] == "（已保存）"  # 哨兵占位
    assert merged["api_base"] == "https://api.deepseek.com/v1"


# ---------- 打分模型按群可配 ----------


def test_validate_scorer_all_or_nothing():
    cfg = _valid_cfg()
    cfg["scorer_model"] = "openai/gpt-4o-mini"
    with pytest.raises(LLMConfigValidationError):
        validate_llm_config_fields(cfg)
    cfg = _valid_cfg()
    cfg["scorer_api_key"] = "sk-s"
    with pytest.raises(LLMConfigValidationError):
        validate_llm_config_fields(cfg)
    cfg = _valid_cfg()
    cfg["scorer_model"] = "openai/gpt-4o-mini"
    cfg["scorer_api_key"] = "sk-s"
    with pytest.raises(LLMConfigValidationError):  # 缺 base
        validate_llm_config_fields(cfg)
    cfg["scorer_api_base"] = "https://api.openai.com/v1"
    validate_llm_config_fields(cfg)
    cfg["scorer_reasoning_effort"] = "ultra"
    with pytest.raises(LLMConfigValidationError):
        validate_llm_config_fields(cfg)


@pytest.mark.asyncio
async def test_resolve_scorer_custom(enc_key):
    row = _make_row(
        scorer_model="gpt-4o-mini",
        scorer_api_key_enc=encrypt_api_key("sk-scorer-key"),
        scorer_api_base="https://api.openai.com/v1",
        scorer_reasoning_effort="low",
    )
    repo = AsyncMock()
    repo.get_llm_config.return_value = row
    cfg = await resolve_chat_llm_config(AsyncMock(), -100123, repo)
    assert cfg.scorer.is_custom is True
    assert cfg.scorer.model == "openai/gpt-4o-mini"
    assert cfg.scorer.api_key == "sk-scorer-key"
    assert cfg.scorer.api_base == "https://api.openai.com/v1"
    assert cfg.scorer.reasoning_effort == "low"


@pytest.mark.asyncio
async def test_resolve_scorer_fallback_to_proactive_global(enc_key, monkeypatch):
    # 无按群打分配置 + 全局 PROACTIVE_LLM_* 有值 → 走全局（今日行为不变）
    monkeypatch.setattr(settings, "PROACTIVE_LLM_MODEL", "openai/small-model")
    monkeypatch.setattr(settings, "PROACTIVE_LLM_API_KEY", "sk-proactive")
    monkeypatch.setattr(settings, "PROACTIVE_LLM_API_BASE", "https://proactive.example/v1")
    row = _make_row()
    repo = AsyncMock()
    repo.get_llm_config.return_value = row
    cfg = await resolve_chat_llm_config(AsyncMock(), -100123, repo)
    assert cfg.scorer.is_custom is False
    assert cfg.scorer.model == "openai/small-model"
    assert cfg.scorer.api_key == "sk-proactive"


@pytest.mark.asyncio
async def test_resolve_scorer_fallback_to_chat_main(enc_key, monkeypatch):
    # 无按群打分配置 + 全局 PROACTIVE_LLM_* 为空 → 退到本群主配置
    monkeypatch.setattr(settings, "PROACTIVE_LLM_MODEL", None)
    monkeypatch.setattr(settings, "PROACTIVE_LLM_API_KEY", None)
    monkeypatch.setattr(settings, "PROACTIVE_LLM_API_BASE", None)
    monkeypatch.setattr(settings, "PROACTIVE_LLM_REASONING_EFFORT", None)
    row = _make_row()
    repo = AsyncMock()
    repo.get_llm_config.return_value = row
    cfg = await resolve_chat_llm_config(AsyncMock(), -100123, repo)
    assert cfg.scorer.is_custom is False
    assert cfg.scorer.model == "openai/deepseek-chat"
    assert cfg.scorer.api_key == "sk-test-main-key"


@pytest.mark.asyncio
async def test_resolve_scorer_incomplete_raises(enc_key):
    row = _make_row(scorer_model="openai/gpt-4o-mini")  # 缺 key/base
    repo = AsyncMock()
    repo.get_llm_config.return_value = row
    with pytest.raises(LLMConfigError):
        await resolve_chat_llm_config(AsyncMock(), -100123, repo)


def test_parse_scorer_fields():
    ok, v = _parse_llm_field_value("scorer_model", "openai/gpt-4o-mini")
    assert (ok, v) == (True, "openai/gpt-4o-mini")
    ok, v = _parse_llm_field_value("scorer_api_key", "-")
    assert (ok, v) == (True, None)
    ok, _ = _parse_llm_field_value("scorer_api_base", "example.com")
    assert ok is False
    ok, v = _parse_llm_field_value("scorer_reasoning_effort", "low")
    assert (ok, v) == (True, "low")


# ---------- 面板草稿在字段切换时不丢失 ----------


def _make_llm_callback(data):
    cb = MagicMock()
    cb.data = data
    cb.message = MagicMock()
    cb.message.edit_text = AsyncMock()
    cb.answer = AsyncMock()
    cb.from_user = MagicMock(id=12345)
    cb.bot = AsyncMock()
    return cb


@pytest.mark.asyncio
async def test_cb_llm_input_preserves_draft():
    """回归：点另一个字段按钮时，已填的草稿不能被 state.clear() 清掉"""
    from src.bot.handlers.admin.llmconfig import cb_llm_input

    chat = MagicMock(chat_id=-1001234567890, title="T")
    cb = _make_llm_callback("adm:llm:-1001234567890:api_key")
    state = AsyncMock()
    state.get_data = AsyncMock(return_value={"llm_draft": {"model": "openai/x"}})
    mock_repo = AsyncMock()
    mock_repo.get_chat.return_value = chat

    await cb_llm_input(cb, state, AsyncMock(), chat_repo=mock_repo)

    state.update_data.assert_called_once_with(
        panel_chat_id=-1001234567890,
        config_key="api_key",
        config_scope="llm_config",
        llm_draft={"model": "openai/x"},
    )


@pytest.mark.asyncio
async def test_cb_llm_menu_preserves_draft():
    """回归：从字段输入点"返回"回菜单时，草稿保留"""
    from src.bot.handlers.admin.llmconfig import cb_llm_menu

    chat = MagicMock(chat_id=-1001234567890, title="T")
    cb = _make_llm_callback("adm:llmmenu:-1001234567890")
    state = AsyncMock()
    state.get_data = AsyncMock(return_value={"llm_draft": {"model": "openai/x"}})
    mock_repo = AsyncMock()
    mock_repo.get_chat.return_value = chat
    mock_repo.get_llm_config.return_value = None

    await cb_llm_menu(cb, state, AsyncMock(), chat_repo=mock_repo)

    state.update_data.assert_called_once_with(llm_draft={"model": "openai/x"})
    text = cb.message.edit_text.call_args.args[0]
    assert "openai/x" in text  # 草稿仍展示在菜单里


# ---------- key 失效直接报错（2B，不回退全局） ----------


@pytest.mark.asyncio
async def test_handle_agent_chat_auth_error_no_fallback(enc_key, fake_redis):
    from src.bot.handlers.chat import handle_agent_chat

    message = MagicMock()
    message.chat.type = "supergroup"
    message.chat.id = -100123456789
    message.chat.title = "Test Group"
    message.chat.username = None
    message.message_id = 1001
    message.text = "@test_bot 帮我总结一下"
    message.caption = None
    message.reply_to_message = None
    message.photo = None
    message.document = None
    message.from_user = MagicMock(
        id=101, full_name="Alice", username="alice", is_bot=False
    )

    bot = AsyncMock()
    bot.get_me.return_value = MagicMock(
        id=999, username="test_bot", full_name="Test Bot", is_bot=True
    )
    message.bot = bot

    mock_session = AsyncMock()
    mock_agent_svc = AsyncMock()
    mock_agent_svc.chat.side_effect = litellm.AuthenticationError(
        "bad key", llm_provider="openai", model="openai/deepseek-chat"
    )
    mock_mem_svc = AsyncMock()
    mock_mem_svc.build_working_memory.return_value = []

    mock_chat_repo = AsyncMock()
    mock_chat_repo.get_chat.return_value = MagicMock(
        timezone="Asia/Shanghai", system_prompt=None
    )
    mock_chat_repo.get_llm_config.return_value = _make_row(chat_id=-100123456789)

    with patch(
        "src.bot.handlers.chat.safe_send_message",
        new=AsyncMock(return_value=[]),
    ) as mock_send, patch(
        "src.bot.handlers.chat._keep_typing_alive", new=AsyncMock()
    ), patch(
        "src.bot.handlers.chat.check_and_handle_negative_feedback",
        new=AsyncMock(return_value=False),
    ):
        await handle_agent_chat(
            message=message,
            session=mock_session,
            agent_service=mock_agent_svc,
            memory_service=mock_mem_svc,
            chat_repo=mock_chat_repo,
            redis_client=fake_redis,
        )

    assert mock_send.call_count == 1
    text = mock_send.call_args.kwargs["text"]
    assert "API Key 已失效" in text


# ---------- 保存：修饰字段独立保留 ----------


@pytest.mark.asyncio
async def test_cb_llm_save_keeps_vision_mode_alone(enc_key, monkeypatch):
    """只填 vision_mode 也能保存：视觉三件套为空时不静默丢弃"""
    import src.bot.handlers.admin.llmconfig as llmconfig_mod
    from src.bot.handlers.admin.llmconfig import cb_llm_save

    monkeypatch.setattr(llmconfig_mod, "test_llm_triple", AsyncMock())

    chat_id = -100123
    row = _make_row()  # 主三件套已保存，视觉全空

    state = AsyncMock()
    state.get_data = AsyncMock(return_value={"llm_draft": {"vision_mode": "adapter"}})
    repo = AsyncMock()
    repo.get_llm_config = AsyncMock(return_value=row)
    repo.upsert_llm_config = AsyncMock()
    session = AsyncMock()

    cb = MagicMock()
    cb.data = f"adm:llmsave:{chat_id}"
    cb.message = MagicMock()
    cb.message.edit_text = AsyncMock()
    cb.answer = AsyncMock()

    await cb_llm_save(cb, state, session, chat_repo=repo)

    repo.upsert_llm_config.assert_awaited_once()
    call = repo.upsert_llm_config.await_args
    assert call.args[1] == chat_id  # upsert_llm_config(session, chat_id, **kwargs)
    kwargs = call.kwargs
    assert kwargs["vision_mode"] == "adapter"
    assert kwargs["vision_model"] is None
    assert kwargs["vision_api_key_enc"] is None
    assert kwargs["vision_api_base"] is None


# ---------- 解析：vision_mode 独立生效 ----------


@pytest.mark.asyncio
async def test_resolve_vision_mode_direct_without_model(enc_key):
    """只设 vision_mode=direct（无视觉三件套）：强制主模型直接收图，不需要独立视觉服务"""
    row = _make_row(model="gpt-4o", vision_mode="direct")  # gpt-4o 不在自动探测名单内
    repo = AsyncMock()
    repo.get_llm_config.return_value = row
    cfg = await resolve_chat_llm_config(AsyncMock(), -100123, repo)
    assert cfg.vision is not None
    assert cfg.vision.mode == "direct"
    assert cfg.vision.service is None


@pytest.mark.asyncio
async def test_resolve_vision_mode_adapter_without_model_is_none(enc_key):
    """只设 vision_mode=adapter（无视觉三件套）：adapter 必须有独立视觉模型，视觉不生效"""
    row = _make_row(vision_mode="adapter")
    repo = AsyncMock()
    repo.get_llm_config.return_value = row
    cfg = await resolve_chat_llm_config(AsyncMock(), -100123, repo)
    assert cfg.vision is None


@pytest.mark.asyncio
async def test_resolve_vision_mode_auto_without_model_follows_detect(enc_key):
    """只设 vision_mode=auto：沿用自动探测（主模型命中名单→direct，否则 none→不生效）"""
    row = _make_row(model="gemini-2.5-flash", vision_mode="auto")
    repo = AsyncMock()
    repo.get_llm_config.return_value = row
    cfg = await resolve_chat_llm_config(AsyncMock(), -100123, repo)
    assert cfg.vision is not None
    assert cfg.vision.mode == "direct"

    row2 = _make_row(model="deepseek-chat", vision_mode="auto")
    repo.get_llm_config.return_value = row2
    cfg2 = await resolve_chat_llm_config(AsyncMock(), -100123, repo)
    assert cfg2.vision is None
