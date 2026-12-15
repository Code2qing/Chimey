"""测试本地 templates/*.json 模板加载与人设/TTS 音色幂等一键导入逻辑。"""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.bot.handlers.admin.personas import cb_persona_import_templates
from src.bot.handlers.admin.tts_hub import cb_tts_import_template_voices
from src.services.templates import (
    clear_template_caches,
    get_embedding_provider_template,
    get_rerank_provider_template,
    load_embedding_provider_templates,
    load_llm_provider_templates,
    load_persona_templates,
    load_rerank_provider_templates,
    load_tts_provider_templates,
)


def test_repo_templates_load_cleanly_and_cover_expected_presets():
    clear_template_caches()
    personas = load_persona_templates()
    tts_presets = load_tts_provider_templates()
    llm_presets = load_llm_provider_templates()
    embed_presets = load_embedding_provider_templates()
    rerank_presets = load_rerank_provider_templates()

    assert len(personas) >= 3
    assert all(p.name and p.prompt for p in personas)
    assert any(p.id == "fish_audio" and p.voices for p in tts_presets)
    assert {p.protocol for p in llm_presets} >= {"openai_compat", "anthropic", "gemini"}
    assert len(embed_presets) >= 4
    assert len(rerank_presets) >= 4

    cf_embed = get_embedding_provider_template("cloudflare")
    assert cf_embed is not None and cf_embed.requires_account_id
    assert cf_embed.resolve_api_base("my-acc") == "https://api.cloudflare.com/client/v4/accounts/my-acc/ai/v1"

    cf_rerank = get_rerank_provider_template("cloudflare")
    assert cf_rerank is not None and cf_rerank.requires_account_id
    assert cf_rerank.resolve_api_base("my-acc") == "https://api.cloudflare.com/client/v4/accounts/my-acc/ai/run"


class _FakeSession:
    @asynccontextmanager
    async def begin_nested(self):
        yield self


class _FakeSF:
    @asynccontextmanager
    async def __call__(self):
        yield _FakeSession()

    @asynccontextmanager
    async def begin(self):
        yield _FakeSession()


@pytest.mark.asyncio
async def test_persona_one_click_import_idempotent_and_auto_binds_voice():
    templates = load_persona_templates()
    first = templates[0]
    existing_preset = SimpleNamespace(id=1, name=first.name)
    created_ids = []

    async def fake_create_preset(session, name, prompt, description=None):
        pid = len(created_ids) + 10
        created_ids.append(name)
        return SimpleNamespace(id=pid, name=name, prompt=prompt, description=description)

    persona_repo = SimpleNamespace(
        list_presets=AsyncMock(return_value=[existing_preset]),
        create_preset=AsyncMock(side_effect=fake_create_preset),
        update_preset=AsyncMock(),
        list_presets_with_counts=AsyncMock(return_value=[]),
    )
    second_voice_name = templates[1].recommended_voice_name
    tts_repo = SimpleNamespace(
        list_voices=AsyncMock(
            return_value=[SimpleNamespace(id=99, display_name=second_voice_name)]
            if second_voice_name
            else []
        )
    )

    callback = MagicMock()
    callback.data = "adm:persona:import_tpl"
    callback.message = MagicMock()
    callback.message.edit_text = AsyncMock()
    callback.answer = AsyncMock()
    state = MagicMock(clear=AsyncMock())

    await cb_persona_import_templates(
        callback,
        state,
        session_factory=_FakeSF(),
        persona_repo=persona_repo,
        tts_repository=tts_repo,
    )
    assert len(created_ids) == len(templates) - 1
    assert first.name not in created_ids
    if second_voice_name:
        persona_repo.update_preset.assert_awaited()


@pytest.mark.asyncio
async def test_tts_provider_one_click_voice_import_idempotent():
    fish_prov = SimpleNamespace(
        id=5,
        name="Fish Audio",
        protocol="openai_compat",
        api_base="https://api.fish.audio/compat/v1",
        api_key_enc="",
        extra_headers={},
        voices=[SimpleNamespace(display_name="温柔女声 (S3 免费档)", id=1, model_key="fish-audio/s3-pro-free")],
    )
    tts_repo = SimpleNamespace(
        get_provider=AsyncMock(return_value=fish_prov),
        create_voice=AsyncMock(),
    )
    callback = MagicMock()
    callback.data = "adm:ttsvoice_import:5"
    callback.message = MagicMock()
    callback.message.edit_text = AsyncMock()
    callback.answer = AsyncMock()
    state = MagicMock(clear=AsyncMock())

    await cb_tts_import_template_voices(
        callback, state, session_factory=_FakeSF(), tts_repository=tts_repo
    )
    # Fish 模板共 3 个音色，其中 1 个已存在，应仅创建 2 个
    assert tts_repo.create_voice.await_count == 2


@pytest.mark.asyncio
async def test_llm_preset_provider_input_accepted_by_proactive_dispatcher():
    """C1 回归：add_provider_preset 必须被 handle_config_value_input 正常路由到 handle_llm_hub_input。"""
    from unittest.mock import patch

    from src.bot.handlers.admin.consts import LLM_HUB_INPUT_FIELDS
    from src.bot.handlers.admin.proactive import handle_config_value_input

    assert "add_provider_preset" in LLM_HUB_INPUT_FIELDS
    msg = MagicMock(text="sk-preset-secret", chat=MagicMock(id=123), bot=AsyncMock())
    state = MagicMock()
    state.get_data = AsyncMock(
        return_value={
            "config_scope": "llm_hub",
            "config_key": "add_provider_preset",
            "preset_name": "DeepSeek",
            "preset_protocol": "openai_compat",
            "preset_api_base": "https://api.deepseek.com/v1",
        }
    )
    state.clear = AsyncMock()

    with patch("src.bot.handlers.admin.proactive.handle_llm_hub_input", new=AsyncMock()) as mock_hub:
        await handle_config_value_input(msg, state, _FakeSF())
    mock_hub.assert_awaited_once()
    state.clear.assert_not_awaited()


@pytest.mark.asyncio
async def test_retrieval_wizard_clears_stale_query_instruction_and_blocks_empty_rerank_key(monkeypatch):
    """H3 & M3 回归：切换至无指令前缀模板时清空旧前缀；Rerank 向导拒绝 '-' 空 Key。"""
    from cryptography.fernet import Fernet

    from src.bot.handlers.admin.retrieval_wizard import handle_retrieval_wizard_input
    from src.config import settings
    from src.services.global_config import GlobalConfigStore

    monkeypatch.setattr(settings, "LLM_CONFIG_ENCRYPTION_KEY", Fernet.generate_key().decode())
    store = GlobalConfigStore(repo=AsyncMock())
    sf = _FakeSF()
    await store.set_value(sf, "embedding_query_instruction", "Instruct: old\nQuery: ")
    assert store.get().embedding_query_instruction == "Instruct: old\nQuery: "

    # 切到 siliconflow（default_query_instruction=""）应清空旧前缀
    msg_emb = MagicMock(
        text="sk-sf-key",
        chat=MagicMock(id=123),
        bot=AsyncMock(),
        delete=AsyncMock(),
    )
    state_emb = MagicMock(
        get_data=AsyncMock(return_value={"wizard_kind": "embed", "wizard_tpl_id": "siliconflow"}),
        clear=AsyncMock(),
    )
    await handle_retrieval_wizard_input(msg_emb, state_emb, sf, config_store=store)
    assert store.get().embedding_model == "BAAI/bge-m3"
    assert store.get().embedding_query_instruction == ""

    # Rerank 向导发送 '-' 应拦截并保持原配置不被写入
    msg_rr = MagicMock(text="-", chat=MagicMock(id=123), bot=AsyncMock(), delete=AsyncMock())
    state_rr = MagicMock(
        get_data=AsyncMock(return_value={"wizard_kind": "rerank", "wizard_tpl_id": "siliconflow"}),
        clear=AsyncMock(),
    )
    await handle_retrieval_wizard_input(msg_rr, state_rr, sf, config_store=store)
    assert store.get().rerank_api_base is None
    state_rr.clear.assert_not_awaited()

