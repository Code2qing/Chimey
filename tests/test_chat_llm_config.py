"""动态 LLM 供应商、模型注册表、角色槽位绑定、积分计费与控制台面板测试。"""

from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from cryptography.fernet import Fernet

from src.bot.handlers.admin.llmconfig import (
    cb_llm_bind_model,
    cb_llm_cycle_effort,
    cb_llm_reset,
    cb_llm_slot_picker,
)
from src.bot.handlers.admin.providers import (
    cb_llm_hub,
    cb_model_delete,
    cb_model_delete_confirm,
    cb_model_detail,
    cb_model_test,
    cb_model_toggle,
    cb_provider_delete,
    cb_provider_delete_confirm,
    cb_provider_detail,
    handle_llm_hub_input,
)
from src.bot.handlers.chat import handle_agent_chat
from src.config import settings
from src.db.models import ChatLLMConfig, LLMModel, LLMProvider
from src.services.agent import AgentChatResponse
from src.services.billing import (
    LLMCallUsage,
    ModelPricing,
    append_quota_footer,
    calculate_credits,
    strip_quota_footer,
)
from src.services.llm_config import (
    LLMConfigError,
    LLMConfigValidationError,
    LLMNotConfiguredError,
    check_encryption_key,
    decrypt_api_key,
    encrypt_api_key,
    mask_api_key,
    normalize_model_name,
    resolve_chat_llm_config,
)
from src.utils.timezone import get_chat_today_start
from tests.conftest import FakeSessionFactory

TEST_KEY = Fernet.generate_key().decode()


@pytest.fixture
def enc_key(monkeypatch):
    monkeypatch.setattr(settings, "LLM_CONFIG_ENCRYPTION_KEY", TEST_KEY)
    return TEST_KEY


def _make_provider(
    pid: int = 1,
    name: str = "DeepSeek",
    api_base: str = "https://api.deepseek.com/v1",
    api_key: str = "sk-test-main-key",
) -> LLMProvider:
    return LLMProvider(
        id=pid,
        name=name,
        api_base=api_base,
        api_key_enc=encrypt_api_key(api_key),
    )


def _make_model(
    mid: int = 10,
    provider: LLMProvider | None = None,
    model_key: str = "deepseek-chat",
    display_name: str = "DeepSeek-V3",
    supports_vision: bool = False,
    supports_reasoning: bool = False,
    input_price_per_m: float = 2000.0,
    cached_input_price_per_m: float | None = 500.0,
    output_price_per_m: float = 8000.0,
) -> LLMModel:
    prov = provider or _make_provider()
    m = LLMModel(
        id=mid,
        provider_id=prov.id,
        model_key=model_key,
        display_name=display_name,
        supports_vision=supports_vision,
        supports_reasoning=supports_reasoning,
        input_price_per_m=input_price_per_m,
        cached_input_price_per_m=cached_input_price_per_m,
        output_price_per_m=output_price_per_m,
    )
    m.provider = prov
    return m


# ---------- 1. 加密与工具函数 ----------


def test_encrypt_decrypt_roundtrip(enc_key):
    enc = encrypt_api_key("sk-plain-key-123")
    assert enc != "sk-plain-key-123"
    assert decrypt_api_key(enc) == "sk-plain-key-123"


def test_encryption_key_whitespace_tolerated(monkeypatch):
    monkeypatch.setattr(settings, "LLM_CONFIG_ENCRYPTION_KEY", f"  {TEST_KEY} \n")
    assert check_encryption_key() is None
    assert decrypt_api_key(encrypt_api_key("sk-x")) == "sk-x"


def test_check_encryption_key_reports_problem(monkeypatch):
    monkeypatch.setattr(settings, "LLM_CONFIG_ENCRYPTION_KEY", "not-a-valid-key")
    assert "非法" in (check_encryption_key() or "")
    monkeypatch.setattr(settings, "LLM_CONFIG_ENCRYPTION_KEY", None)
    assert "未配置" in (check_encryption_key() or "")


def test_decrypt_missing_key_raises_llm_config_error(monkeypatch):
    monkeypatch.setattr(settings, "LLM_CONFIG_ENCRYPTION_KEY", None)
    with pytest.raises(LLMConfigError):
        decrypt_api_key("whatever")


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
    assert mask_api_key(None) == "未设置"
    assert mask_api_key("short") == "****"
    assert mask_api_key("sk-abcdef1234") == "sk-…1234"


def test_normalize_model_name():
    """验证原生协议模式下保留厂商原生模型 ID，不再强制拼接 openai/ / gemini/ / anthropic/ 前缀。"""
    assert normalize_model_name("  deepseek-chat ", "https://api.deepseek.com/v1") == "deepseek-chat"
    assert normalize_model_name("@cf/qwen/qwen3-embedding-0.6b", "https://api.cloudflare.com/v1") == "@cf/qwen/qwen3-embedding-0.6b"
    assert normalize_model_name("gemini-2.0-flash", None) == "gemini-2.0-flash"
    assert normalize_model_name("claude-4-sonnet", None) == "claude-4-sonnet"


# ---------- 2. Token 积分换算与缓存价格区分 ----------


def test_calculate_credits_with_cache_discount():
    pricing = ModelPricing(
        provider_name="DeepSeek",
        model_key="deepseek-chat",
        input_price_per_m=2000.0,
        cached_input_price_per_m=500.0,
        output_price_per_m=8000.0,
    )
    # 总输入 10,000（其中缓存命中 8,000，未缓存 2,000），输出 500
    # uncached: 2000 * 2000 / 1M = 4.0
    # cached:   8000 * 500  / 1M = 4.0
    # output:   500  * 8000 / 1M = 4.0
    # 合计 = 12.0 积分
    cost = calculate_credits(10000, 8000, 500, pricing)
    assert pytest.approx(cost) == 12.0


def test_calculate_credits_without_cache_price_falls_back_to_input_price():
    pricing = ModelPricing(
        provider_name="OpenAI",
        model_key="gpt-5",
        input_price_per_m=3000.0,
        cached_input_price_per_m=None,
        output_price_per_m=9000.0,
    )
    cost = calculate_credits(10000, 5000, 1000, pricing)
    # 10,000 * 3000 / 1M + 1000 * 9000 / 1M = 30 + 9 = 39
    assert pytest.approx(cost) == 39.0


def test_quota_footer_append_and_strip():
    body = "这是机器人的回答正文。"
    with_footer = append_quota_footer(
        body, cost=4.2, remaining=995.8, daily_limit=1000, total_tokens=1580
    )
    assert (
        "⚡ 本次消耗 `4.20` Credits（`1,580` Tokens） ｜ 今日剩余 `995.80 / 1000`"
        in with_footer
    )
    assert strip_quota_footer(with_footer) == body

    # 模拟 Telegram 客户端渲染后去掉了 Markdown > 与反引号的纯文本
    rendered_text = "这是机器人的回答正文。\n\n⚡ 本次消耗 4.20 Credits（1,580 Tokens） ｜ 今日剩余 995.80 / 1000"
    assert strip_quota_footer(rendered_text) == body

    # 旧格式（积分）尾巴仍须能剥离：历史消息里残留的旧尾巴不能漏进记忆
    legacy_text = "这是机器人的回答正文。\n\n⚡ 本次消耗 4.20 积分（1,580 Tokens） ｜ 今日剩余 995.80 / 1000"
    assert strip_quota_footer(legacy_text) == body

    # S4 回归：正文中间引用或介绍积分格式示例、后面仍有正文段落时，绝不能截断误删正文！
    probe1 = "格式示例：\n> ⚡ 本次消耗 `3.00` Credits（`1,200` Tokens） ｜ 今日剩余 `97.00 / 100`\n\n上面是尾巴的样子，后面还有正文段落。"
    assert strip_quota_footer(probe1) == probe1

    probe2 = "第一段\n\n⚡ 本次消耗统计口径说明：…积分 ｜ 今日剩余也会展示。\n\n第二段正文。"
    assert strip_quota_footer(probe2) == probe2


def test_get_chat_today_start_respects_timezone():
    utc_now = datetime(2026, 11, 2, 18, 30, 0, tzinfo=ZoneInfo("UTC"))
    # Asia/Shanghai 已经是 2026-11-03 02:30:00，所以今日零点是 11-03 00:00:00+08:00
    sh_start = get_chat_today_start("Asia/Shanghai", now=utc_now)
    assert sh_start.year == 2026
    assert sh_start.month == 11
    assert sh_start.day == 3
    assert sh_start.hour == 0
    assert sh_start.minute == 0

    # UTC 仍是 2026-11-02 18:30:00，所以今日零点是 11-02 00:00:00+00:00
    utc_start = get_chat_today_start("UTC", now=utc_now)
    assert utc_start.day == 2
    assert utc_start.hour == 0


# ---------- 3. 三级回退模型路由解析 ----------


@pytest.mark.asyncio
async def test_resolve_raises_when_neither_chat_nor_global_configured(enc_key):
    repo = AsyncMock()
    repo.get_llm_config = AsyncMock(return_value=None)
    with pytest.raises(LLMNotConfiguredError):
        await resolve_chat_llm_config(AsyncMock(), -100123, repo)


@pytest.mark.asyncio
async def test_resolve_inherits_global_when_chat_not_configured(enc_key):
    global_main = _make_model(
        mid=1,
        model_key="deepseek-chat",
        supports_vision=False,
        supports_reasoning=True,
        input_price_per_m=1500.0,
    )
    global_vision = _make_model(
        mid=2,
        model_key="Qwen/Qwen2.5-VL-72B",
        supports_vision=True,
    )
    global_row = ChatLLMConfig(
        chat_id=0,
        main_model_id=1,
        main_reasoning_effort="medium",
        vision_model_id=2,
    )
    global_row.main_model = global_main
    global_row.vision_model = global_vision
    global_row.scorer_model = None

    repo = AsyncMock()
    repo.get_llm_config = AsyncMock(
        side_effect=lambda _s, cid: global_row if cid == 0 else None
    )

    cfg = await resolve_chat_llm_config(AsyncMock(), -100123, repo)
    assert cfg.is_custom is False
    assert cfg.model == "deepseek-chat"
    assert cfg.reasoning_effort == "medium"
    assert cfg.pricing.input_price_per_m == 1500.0
    assert cfg.vision is not None
    assert cfg.vision.mode == "adapter"
    assert cfg.vision.model == "Qwen/Qwen2.5-VL-72B"
    # 打分模型未单独指定，自动回退至主模型
    assert cfg.scorer.model == "deepseek-chat"


@pytest.mark.asyncio
async def test_resolve_per_chat_override_and_direct_vision(enc_key):
    prov = _make_provider(name="OpenAI", api_base="https://api.openai.com/v1", api_key="sk-oa")
    chat_main = _make_model(
        mid=5,
        provider=prov,
        model_key="gpt-5",
        display_name="GPT-5",
        supports_vision=True,
        supports_reasoning=False,
    )
    chat_row = ChatLLMConfig(
        chat_id=-100123,
        main_model_id=5,
        # 即使脏数据带了 reasoning_effort，但模型 supports_reasoning=False，应被自动忽略为 None
        main_reasoning_effort="high",
    )
    chat_row.main_model = chat_main
    chat_row.vision_model = None
    chat_row.scorer_model = None

    repo = AsyncMock()
    repo.get_llm_config = AsyncMock(
        side_effect=lambda _s, cid: chat_row if cid == -100123 else None
    )

    cfg = await resolve_chat_llm_config(AsyncMock(), -100123, repo)
    assert cfg.is_custom is True
    assert cfg.model == "gpt-5"
    assert cfg.reasoning_effort is None
    assert cfg.supports_vision is True
    # 主模型原生支持多模态且未配独立视觉转写模型 -> direct
    assert cfg.vision is not None
    assert cfg.vision.mode == "direct"
    assert cfg.vision.model == ""


# ---------- 4. 群聊回答计费落库 + 消息尾部展示 + 入库剥离防污染 ----------


@pytest.mark.asyncio
async def test_handle_agent_chat_records_usage_and_strips_footer_in_stream(
    fake_redis, enc_key
):
    message = MagicMock()
    message.chat.type = "supergroup"
    message.chat.id = -100123456789
    message.chat.title = "Test Group"
    message.chat.username = None
    message.message_id = 1001
    message.text = "@test_bot 帮我查一下"
    message.caption = None
    message.reply_to_message = None
    message.photo = None
    message.from_user = MagicMock(
        id=101, full_name="Alice", username="alice", is_bot=False
    )

    bot = AsyncMock()
    bot.me.return_value = MagicMock(
        id=999, username="test_bot", full_name="Test Bot", is_bot=True
    )
    message.bot = bot

    mock_session = AsyncMock()
    fake_factory = FakeSessionFactory(mock_session)
    usage_item = LLMCallUsage(
        provider_name="DeepSeek",
        model_key="deepseek-chat",
        prompt_tokens=2000,
        cached_tokens=1000,
        completion_tokens=300,
        credits_cost=4.5,
        scene="agent_chat",
    )
    agent_reply = AgentChatResponse(
        "查询结果如下：一切正常。",
        total_credits=4.5,
        prompt_tokens=2000,
        cached_tokens=1000,
        completion_tokens=300,
        usage_records=[usage_item],
    )
    mock_run_agent = AsyncMock(return_value=agent_reply)

    prov = _make_provider()
    main_mdl = _make_model(mid=1, provider=prov)
    global_cfg = ChatLLMConfig(chat_id=0, main_model_id=1)
    global_cfg.main_model = main_mdl
    global_cfg.vision_model = None
    global_cfg.scorer_model = None

    mock_chat_repo = AsyncMock()
    mock_chat_repo.get_chat.return_value = MagicMock(
        timezone="Asia/Shanghai",
        system_prompt=None,
        agent_daily_limit=1000.0,
        agent_max_concurrency=2,
        agent_user_rate_limit_count=5,
        agent_user_rate_limit_window=600,
    )
    mock_chat_repo.get_llm_config = AsyncMock(
        side_effect=lambda _s, cid: global_cfg if cid == 0 else None
    )

    mock_llm_repo = AsyncMock()
    # 模拟此前已用 10.0 积分，加上本次 4.5 共 14.5 积分，剩余 985.50
    mock_llm_repo.get_daily_quota_used.side_effect = [10.0, 14.5]

    def _fake_send(bot, chat_id, text, reply_to_message_id=None, parse_mode=None):
        sent = MagicMock()
        sent.chat.id = chat_id
        sent.chat.title = "Test Group"
        sent.message_id = 1002
        sent.from_user = MagicMock(
            id=999, full_name="Test Bot", username="test_bot", is_bot=True
        )
        # 模拟 Telegram 发送后返回的 Message.text 包含积分尾巴
        sent.text = text
        sent.caption = None
        sent.photo = None
        sent.document = None
        sent.voice = None
        sent.sticker = None
        sent.video = None
        sent.forward_origin = None
        sent.reply_to_message = message
        sent.date = datetime(2026, 11, 2, 12, 0, 0)
        return [sent]

    with (
        patch(
            "src.bot.handlers.chat.safe_send_message",
            new=AsyncMock(side_effect=_fake_send),
        ) as mock_send,
        patch("src.bot.handlers.chat._keep_typing_alive", new=AsyncMock()),
        patch("src.bot.handlers.chat_helpers.memory_service.build_working_memory", new=AsyncMock(return_value=[])),
        patch("src.bot.handlers.chat.agent_service.chat", mock_run_agent),
    ):
        await handle_agent_chat(
            message=message,
            session_factory=fake_factory,
            chat_repo=mock_chat_repo,
            llm_repo=mock_llm_repo,
            redis_client=fake_redis,
        )

    # 1. 验证消耗记录写入了数据库账本
    mock_llm_repo.record_usage.assert_called_once()
    rec_kwargs = mock_llm_repo.record_usage.call_args.kwargs
    assert rec_kwargs["chat_id"] == -100123456789
    assert rec_kwargs["user_id"] == 101
    assert rec_kwargs["counts_toward_quota"] is True
    assert rec_kwargs["credits_cost"] == 4.5

    # 2. 验证发给 Telegram 的文本带有积分消耗、总 Token 数与剩余额度尾巴
    sent_text = mock_send.call_args.kwargs["text"]
    assert "查询结果如下：一切正常。" in sent_text
    assert "本次消耗 `4.50` Credits（`2,300` Tokens）" in sent_text
    assert "今日剩余 `985.50 / 1000`" in sent_text

    # 3. 验证推入 Redis Stream 落库的历史记忆已剥离积分尾巴！
    _, stream_data = fake_redis.streams["tg:stream:messages"][0]
    assert stream_data["text"] == "查询结果如下：一切正常。"
    assert "本次消耗" not in stream_data["text"]


# ---------- 5. 超管控制台：供应商与模型管理 + 角色槽位绑定 ----------


def _make_cb(data: str) -> MagicMock:
    cb = MagicMock()
    cb.data = data
    cb.message = MagicMock()
    cb.message.edit_text = AsyncMock()
    cb.answer = AsyncMock()
    return cb


@pytest.mark.asyncio
async def test_admin_llm_hub_and_provider_crud(enc_key):
    repo = AsyncMock()
    prov = _make_provider(pid=1, name="DeepSeek")
    mdl = _make_model(mid=10, provider=prov)
    prov.models = [mdl]
    repo.get_binding.return_value = None
    repo.list_providers.return_value = [prov]
    repo.get_provider.return_value = prov
    repo.get_model.return_value = mdl

    state = AsyncMock()
    session = AsyncMock()
    fake_factory = FakeSessionFactory(session)

    # 1. 打开 🌐 模型与供应商总览
    cb1 = _make_cb("adm:llmhub")
    await cb_llm_hub(cb1, state, fake_factory, llm_repository=repo)
    rendered_hub = cb1.message.edit_text.call_args.args[0]
    hub_kb = cb1.message.edit_text.call_args.kwargs["reply_markup"]
    hub_btn_texts = [b.text for row in hub_kb.inline_keyboard for b in row]
    assert "模型与供应商管理" in rendered_hub
    assert any("DeepSeek" in t for t in hub_btn_texts)

    # 2. 查看供应商详情
    cb2 = _make_cb("adm:prov:1")
    await cb_provider_detail(cb2, state, fake_factory, llm_repository=repo)
    rendered_prov = cb2.message.edit_text.call_args.args[0]
    assert "DeepSeek-V3" in rendered_prov
    assert "sk-test-main-key" not in rendered_prov  # Key 已掩码

    # 3. 查看模型详情与切换多模态开关
    cb3 = _make_cb("adm:mdl:10")
    await cb_model_detail(cb3, state, fake_factory, llm_repository=repo)
    rendered_mdl = cb3.message.edit_text.call_args.args[0]
    assert "2000" in rendered_mdl
    assert "500" in rendered_mdl
    assert "8000" in rendered_mdl

    cb4 = _make_cb("adm:mdltog:10:vision")
    await cb_model_toggle(cb4, fake_factory, llm_repository=repo)
    # S3：写仓储收到的是本次 begin() 发出的写会话，而非构造时传入的原型
    repo.update_model.assert_called_once_with(fake_factory.write_sessions[0], 10, supports_vision=True)
    assert fake_factory.commit_count == 1


@pytest.mark.asyncio
async def test_admin_add_provider_input_deletes_key_message(enc_key):
    repo = AsyncMock()
    repo.get_provider_by_name.return_value = None
    prov = _make_provider(pid=2, name="SiliconFlow")
    prov.models = []
    repo.create_provider.return_value = prov
    repo.get_provider.return_value = prov

    state = AsyncMock()
    state.get_data.return_value = {
        "config_scope": "llm_hub",
        "config_key": "add_provider",
    }
    msg = MagicMock()
    msg.text = "SiliconFlow\nhttps://api.siliconflow.cn/v1\nsk-sf-secret-9999"
    msg.chat.id = 12345
    msg.delete = AsyncMock()
    msg.bot = AsyncMock()

    fake_factory = FakeSessionFactory()
    await handle_llm_hub_input(msg, state, fake_factory, llm_repository=repo)

    msg.delete.assert_called_once()
    repo.create_provider.assert_called_once()
    assert fake_factory.commit_count == 1
    state.clear.assert_called_once()


@pytest.mark.asyncio
async def test_admin_per_chat_slot_binding_and_effort_cycle(enc_key):
    prov = _make_provider()
    mdl = _make_model(mid=10, provider=prov, supports_reasoning=True)
    chat_cfg = ChatLLMConfig(chat_id=-100123, main_model_id=10, main_reasoning_effort=None)
    chat_cfg.main_model = mdl

    l_repo = AsyncMock()
    l_repo.list_models.return_value = [mdl]
    l_repo.get_binding.return_value = chat_cfg
    l_repo.get_chat_and_global_bindings.return_value = (chat_cfg, None)

    def _apply_binding(*args, **kwargs):
        # M6 方案一：模拟 DB 回写——upsert 后重读应返回档位已更新的对象
        # （旧测试靠已删的死 setattr 原地改 mock 对象来断言重渲染）
        for key, value in kwargs.items():
            setattr(chat_cfg, key, value)

    l_repo.upsert_binding = AsyncMock(side_effect=_apply_binding)

    c_repo = AsyncMock()
    c_repo.get_chat.return_value = MagicMock(chat_id=-100123, title="Test Group")

    state = AsyncMock()
    session = AsyncMock()
    fake_factory = FakeSessionFactory(session)

    # 1. 打开模型点选列表
    cb_slot = _make_cb("adm:llmslot:-100123:main")
    await cb_llm_slot_picker(cb_slot, state, fake_factory, llm_repository=l_repo)
    kb = cb_slot.message.edit_text.call_args.kwargs["reply_markup"]
    cb_datas = [b.callback_data for row in kb.inline_keyboard for b in row]
    assert "adm:llmbind:-100123:main:10" in cb_datas

    # 2. 绑定模型
    cb_bind = _make_cb("adm:llmbind:-100123:main:10")
    await cb_llm_bind_model(
        cb_bind, state, fake_factory, chat_repo=c_repo, llm_repository=l_repo
    )
    l_repo.upsert_binding.assert_called_with(
        # S3：写仓储收到的是本次 begin() 发出的写会话，而非构造时传入的原型
        fake_factory.write_sessions[0], -100123, main_model_id=10
    )

    # 3. 切换思考档位 (None -> low)，并验证刷新后的面板正文与弹窗提示一致显示为 low
    cb_eff = _make_cb("adm:llmeff:-100123:main")
    await cb_llm_cycle_effort(
        cb_eff, fake_factory, chat_repo=c_repo, llm_repository=l_repo
    )
    l_repo.upsert_binding.assert_called_with(
        # S3：第二次 upsert 收到的是第二次 begin() 发出的写会话
        fake_factory.write_sessions[1], -100123, main_reasoning_effort="low"
    )
    refreshed_text = cb_eff.message.edit_text.call_args.args[0]
    assert "主模型思考档位</b>：<code>low</code>" in refreshed_text
    cb_eff.answer.assert_called_with("思考档位：low")

    # 4. 恢复默认
    cb_rst = _make_cb("adm:llmreset:-100123")
    l_repo.delete_binding.return_value = True
    await cb_llm_reset(
        cb_rst, state, fake_factory, chat_repo=c_repo, llm_repository=l_repo
    )
    l_repo.delete_binding.assert_called_once_with(fake_factory.write_sessions[2], -100123)
    assert fake_factory.commit_count == 3


@pytest.mark.asyncio
async def test_admin_model_edit_price_and_connectivity_test(enc_key):
    prov = _make_provider()
    mdl = _make_model(mid=10, provider=prov)
    repo = AsyncMock()
    repo.get_model.return_value = mdl

    state = AsyncMock()
    state.get_data.return_value = {
        "config_scope": "llm_hub",
        "config_key": "edit_model_cache_price",
        "model_id": 10,
    }
    msg = MagicMock()
    msg.text = "250.5"
    msg.chat.id = 12345
    msg.bot = AsyncMock()

    fake_factory = FakeSessionFactory()
    await handle_llm_hub_input(msg, state, fake_factory, llm_repository=repo)
    repo.update_model.assert_called_once()
    assert repo.update_model.call_args.kwargs["cached_input_price_per_m"] == 250.5
    assert fake_factory.commit_count == 1

    # 测试连通性测试按钮
    cb_test = _make_cb("adm:mdltest:10")
    with patch("src.services.llm_config.llm_test_connection", new=AsyncMock()):
        await cb_model_test(cb_test, FakeSessionFactory(), llm_repository=repo)
    last_text = cb_test.message.edit_text.call_args.args[0]
    assert "连通性测试通过" in last_text


@pytest.mark.asyncio
async def test_llm_repository_record_usage_and_daily_quota_sum():
    from src.db.repositories.llm import LLMRepository

    repo = LLMRepository()
    session = AsyncMock()
    session.add = MagicMock()

    log = await repo.record_usage(
        session=session,
        chat_id=-100123,
        scene="agent_chat",
        provider_name="DeepSeek",
        model_key="deepseek-chat",
        prompt_tokens=1500,
        cached_tokens=500,
        completion_tokens=200,
        credits_cost=3.85,
        counts_toward_quota=True,
        user_id=42,
        message_id=99,
    )
    assert log.chat_id == -100123
    assert log.credits_cost == 3.85
    assert log.counts_toward_quota is True
    session.add.assert_called_once_with(log)

    mock_res = MagicMock()
    mock_res.scalar.return_value = 42.75
    session.execute.return_value = mock_res
    used = await repo.get_daily_quota_used(session, -100123, "Asia/Shanghai")
    assert used == 42.75


# ---------- 6. Arlo Review S1-S4 & M1-M9 专项回归测试 ----------


@pytest.mark.asyncio
async def test_resolve_corrupted_provider_or_invalid_repo_raises_error(enc_key):
    """M6 & M7 回归：仓储不满足契约、返回非法类型或供应商缺失时直接抛 LLMConfigError"""
    with pytest.raises(LLMConfigError):
        await resolve_chat_llm_config(AsyncMock(), -100123, object())

    bad_repo = AsyncMock()
    bad_repo.get_llm_config.return_value = "not-a-model-row"
    with pytest.raises(LLMConfigError):
        await resolve_chat_llm_config(AsyncMock(), -100123, bad_repo)

    # 模型缺失 provider 时抛 LLMConfigError
    orphan_model = LLMModel(id=99, provider_id=1, model_key="gpt-5", display_name="GPT-5")
    orphan_model.provider = None
    row = ChatLLMConfig(chat_id=-100123, main_model_id=99)
    row.main_model = orphan_model
    repo = AsyncMock()
    repo.get_llm_config = AsyncMock(return_value=row)
    with pytest.raises(LLMConfigError):
        await resolve_chat_llm_config(AsyncMock(), -100123, repo)


@pytest.mark.asyncio
async def test_resolve_effort_strictly_matches_model_layer_and_same_vision_direct(enc_key):
    """M1 & M5 回归：思考档位严格取自实际生效模型所在层级；主模型支持视觉且绑了同一模型时走 direct"""
    prov = _make_provider()
    g_main = _make_model(
        mid=1,
        provider=prov,
        model_key="gpt-5",
        supports_vision=True,
        supports_reasoning=True,
    )
    global_row = ChatLLMConfig(
        chat_id=0,
        main_model_id=1,
        main_reasoning_effort="low",
        vision_model_id=1,  # 视觉绑了同一个模型
    )
    global_row.main_model = g_main
    global_row.vision_model = g_main
    global_row.scorer_model = None

    # 单群未指定 main_model，但残留了 main_reasoning_effort="high" 和 scorer_reasoning_effort="medium"
    chat_row = ChatLLMConfig(
        chat_id=-100123,
        main_model_id=None,
        main_reasoning_effort="high",
        scorer_model_id=None,
        scorer_reasoning_effort="medium",
    )
    chat_row.main_model = None
    chat_row.vision_model = None
    chat_row.scorer_model = None

    repo = AsyncMock()
    repo.get_llm_config = AsyncMock(
        side_effect=lambda _s, cid: global_row if cid == 0 else chat_row
    )

    cfg = await resolve_chat_llm_config(AsyncMock(), -100123, repo)
    # 主模型来自 global_row -> 档位取 global_row 的 "low"，不被 chat_row 残留的 "high" 污染
    assert cfg.reasoning_effort == "low"
    # 打分模型回退至主模型 -> 档位同样沿用主模型的 "low"
    assert cfg.scorer.reasoning_effort == "low"
    # 视觉绑了与多模态主模型相同的模型 -> 自动走 direct 而非 adapter
    assert cfg.vision is not None
    assert cfg.vision.mode == "direct"


@pytest.mark.asyncio
async def test_custom_chat_auth_error_does_not_fallback_and_settlement_db_error_tolerated(
    fake_redis, enc_key
):
    """M7 & S3 回归：
    1. 按群自定义模型抛出 AuthenticationError 时直接提示本群 Key 失效，不回退；
    2. 账本写入 DB 抛异常时回滚并兜底发出正常回复，绝不吞掉已生成的回答。
    """
    from src.services.llm import LLMAuthError

    message = MagicMock()
    message.chat.type = "supergroup"
    message.chat.id = -100123456789
    message.chat.title = "Test Group"
    message.chat.username = None
    message.message_id = 1001
    message.text = "@test_bot 你好"
    message.caption = None
    message.reply_to_message = None
    message.photo = None
    message.from_user = MagicMock(
        id=101, full_name="Alice", username="alice", is_bot=False
    )

    bot = AsyncMock()
    bot.me.return_value = MagicMock(
        id=999, username="test_bot", full_name="Test Bot", is_bot=True
    )
    message.bot = bot

    prov = _make_provider()
    chat_main = _make_model(mid=5, provider=prov)
    chat_cfg = ChatLLMConfig(chat_id=-100123456789, main_model_id=5)
    chat_cfg.main_model = chat_main
    chat_cfg.vision_model = None
    chat_cfg.scorer_model = None

    prov = _make_provider()
    main_mdl = _make_model(mid=1, provider=prov)
    global_cfg = ChatLLMConfig(chat_id=0, main_model_id=1)
    global_cfg.main_model = main_mdl
    global_cfg.vision_model = None
    global_cfg.scorer_model = None

    mock_chat_repo = AsyncMock()
    mock_chat_repo.get_chat.return_value = MagicMock(
        timezone="Asia/Shanghai",
        system_prompt=None,
        agent_daily_limit=1000.0,
        agent_max_concurrency=2,
        agent_user_rate_limit_count=5,
        agent_user_rate_limit_window=600,
    )
    mock_chat_repo.get_llm_config = AsyncMock(
        side_effect=lambda _s, cid: global_cfg if cid == 0 else None
    )
    mock_chat_repo.get_llm_config = AsyncMock(
        side_effect=lambda _s, cid: chat_cfg if cid == -100123456789 else None
    )

    # 1. 验证按群 Key 失效时直接给群内发友好报错
    auth_err = LLMAuthError("invalid key")

    with (
        patch(
            "src.bot.handlers.chat.safe_send_message", new=AsyncMock(return_value=[])
        ) as mock_send,
        patch("src.bot.handlers.chat._keep_typing_alive", new=AsyncMock()),
        patch("src.bot.handlers.chat_helpers.memory_service.build_working_memory", new=AsyncMock(return_value=[])),
        patch("src.bot.handlers.chat.agent_service.chat", new=AsyncMock(side_effect=auth_err)),
    ):
        await handle_agent_chat(
            message=message,
            session_factory=FakeSessionFactory(),
            chat_repo=mock_chat_repo,
            llm_repo=AsyncMock(),
            redis_client=fake_redis,
        )
        assert "API Key 已失效" in mock_send.call_args.kwargs["text"]

    # 2. 验证写账本 DB 异常时回答依然正常发送
    ok_reply = AgentChatResponse(
        "正常生成的回复",
        total_credits=2.5,
        usage_records=[
            LLMCallUsage(
                provider_name="DeepSeek",
                model_key="deepseek-chat",
                prompt_tokens=100,
                cached_tokens=0,
                completion_tokens=50,
                credits_cost=2.5,
            )
        ],
    )
    failing_llm_repo = AsyncMock()
    failing_llm_repo.record_usage.side_effect = RuntimeError("DB connection lost")
    failing_llm_repo.get_daily_quota_used.side_effect = RuntimeError("DB down")
    mock_session = AsyncMock()
    fake_factory2 = FakeSessionFactory(mock_session)

    with (
        patch(
            "src.bot.handlers.chat.safe_send_message", new=AsyncMock(return_value=[])
        ) as mock_send2,
        patch("src.bot.handlers.chat._keep_typing_alive", new=AsyncMock()),
        patch("src.bot.handlers.chat_helpers.memory_service.build_working_memory", new=AsyncMock(return_value=[])),
        patch("src.bot.handlers.chat.agent_service.chat", new=AsyncMock(return_value=ok_reply)),
    ):
        await handle_agent_chat(
            message=message,
            session_factory=fake_factory2,
            chat_repo=mock_chat_repo,
            llm_repo=failing_llm_repo,
            redis_client=fake_redis,
        )
        assert fake_factory2.rollback_count == 1
        sent_text = mock_send2.call_args.kwargs["text"]
        assert "正常生成的回复" in sent_text
        assert "本次消耗 `2.50` Credits" in sent_text


@pytest.mark.asyncio
async def test_admin_delete_provider_and_model_require_two_step_confirmation(enc_key):
    """M3 回归：删除供应商与删除模型均需先弹出二次确认面板"""
    prov = _make_provider(pid=1, name="DeepSeek")
    mdl = _make_model(mid=10, provider=prov)
    prov.models = [mdl]

    repo = AsyncMock()
    repo.get_provider.return_value = prov
    repo.get_model.return_value = mdl
    repo.list_providers.return_value = []
    repo.get_binding.return_value = None
    repo.delete_provider.return_value = True
    repo.delete_model.return_value = True

    state = AsyncMock()
    session = AsyncMock()
    fake_factory = FakeSessionFactory(session)

    # 1. 点击 adm:provdel:1 只弹确认框，不删库
    cb_confirm_p = _make_cb("adm:provdel:1")
    await cb_provider_delete_confirm(cb_confirm_p, state, fake_factory, llm_repository=repo)
    repo.delete_provider.assert_not_called()
    kb_p = cb_confirm_p.message.edit_text.call_args.kwargs["reply_markup"]
    cb_p_datas = [b.callback_data for row in kb_p.inline_keyboard for b in row]
    assert "adm:provdelok:1" in cb_p_datas

    # 点击 adm:provdelok:1 才真正执行删除
    cb_del_p = _make_cb("adm:provdelok:1")
    await cb_provider_delete(cb_del_p, state, fake_factory, llm_repository=repo)
    # S3：写仓储收到的是本次 begin() 发出的写会话，而非构造时传入的原型
    repo.delete_provider.assert_called_once_with(fake_factory.write_sessions[0], 1)

    # 2. 点击 adm:mdldel:10 只弹确认框，不删库
    cb_confirm_m = _make_cb("adm:mdldel:10")
    await cb_model_delete_confirm(cb_confirm_m, state, fake_factory, llm_repository=repo)
    repo.delete_model.assert_not_called()
    kb_m = cb_confirm_m.message.edit_text.call_args.kwargs["reply_markup"]
    cb_m_datas = [b.callback_data for row in kb_m.inline_keyboard for b in row]
    assert "adm:mdldelok:10" in cb_m_datas

    # 点击 adm:mdldelok:10 才真正执行删除
    cb_del_m = _make_cb("adm:mdldelok:10")
    await cb_model_delete(cb_del_m, state, fake_factory, llm_repository=repo)
    # S3：第二次删除收到的是第二次 begin() 发出的写会话，与第一次不同
    repo.delete_model.assert_called_once_with(fake_factory.write_sessions[1], 10)
    assert fake_factory.write_sessions[0] is not fake_factory.write_sessions[1]
    assert fake_factory.commit_count == 2


@pytest.mark.asyncio
async def test_scorer_retains_usage_on_json_parse_failure():
    """M8 回归：打分器上游响应已产生 Token 消耗但 JSON 解析异常时，仍保留 usage 供账本记录"""
    from src.services.llm_types import ResolvedScorerConfig
    from src.services.proactive.scorer import ProactiveScorer

    pricing = ModelPricing(
        provider_name="SiliconFlow",
        model_key="Qwen2.5-7B",
        input_price_per_m=1000.0,
        output_price_per_m=2000.0,
    )
    scorer = ProactiveScorer()
    scorer_cfg = ResolvedScorerConfig(
        model="Qwen2.5-7B",
        api_base="https://api.siliconflow.cn/v1",
        api_key="sk-test",
        pricing=pricing,
    )
    bad_resp = MagicMock()
    bad_resp.choices = [MagicMock(message=MagicMock(content="这不是合法的JSON"))]
    bad_resp.usage = MagicMock(
        prompt_tokens=1000,
        completion_tokens=100,
        prompt_tokens_details=MagicMock(cached_tokens=0),
    )

    with patch("src.services.proactive.scorer.llm_complete", new=AsyncMock(return_value=bad_resp)):
        decision = await scorer.evaluate(
            chat_title="Test",
            timezone_str="Asia/Shanghai",
            current_time_str="2026-11-02 12:00:00",
            recent_context="hi",
            candidate_track="utility",
            sub_type="question",
            llm_config=scorer_cfg,
        )
    assert decision.decision == "NONE"
    assert decision.usage is not None
    assert decision.usage.prompt_tokens == 1000
    assert pytest.approx(decision.usage.credits_cost) == 1.2


def test_squashed_initial_migration_has_protocol_and_nullable_embedding():
    """验证合并后的单一初始化迁移 0001 包含 llm_providers.protocol 与可空 dialogue_chunks.embedding。"""
    from pathlib import Path

    versions = sorted((Path("alembic/versions")).glob("*.py"))
    assert versions and versions[0].name == "0001_initial_schema.py"
    content = versions[0].read_text(encoding="utf-8")
    assert '"protocol"' in content
    assert "Vector(settings.EMBEDDING_DIMENSIONS), nullable=True" in content
    assert "pg_trgm" not in content
    assert "idx_messages_unchunked_chat_created" in content
    assert "idx_chunks_unembedded_end_time" in content


def test_partial_indexes_compile_correctly_for_postgresql():
    """验证 ORM 元数据中未分块消息与未向量化分块的部分索引均正确编译出 WHERE 谓词。"""
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.schema import CreateIndex

    from src.db.models import DialogueChunk, Message, User

    msg_indexes = {idx.name: idx for idx in Message.__table__.indexes}
    chunk_indexes = {idx.name: idx for idx in DialogueChunk.__table__.indexes}
    user_indexes = {idx.name: idx for idx in User.__table__.indexes}

    assert "idx_messages_unchunked_chat_created_msg" in msg_indexes
    msg_ddl = str(
        CreateIndex(msg_indexes["idx_messages_unchunked_chat_created_msg"]).compile(
            dialect=postgresql.dialect()
        )
    )
    assert "ON messages (chat_id, created_at, message_id)" in msg_ddl
    assert "WHERE chunked IS FALSE" in msg_ddl

    assert "idx_messages_reply_not_null" in msg_indexes
    reply_ddl = str(
        CreateIndex(msg_indexes["idx_messages_reply_not_null"]).compile(
            dialect=postgresql.dialect()
        )
    )
    assert "ON messages (chat_id, reply_to_message_id, message_id)" in reply_ddl
    assert "WHERE reply_to_message_id IS NOT NULL" in reply_ddl

    assert "idx_users_alias_search_bigm" in user_indexes
    user_ddl = str(
        CreateIndex(user_indexes["idx_users_alias_search_bigm"]).compile(
            dialect=postgresql.dialect()
        )
    )
    assert "USING gin (alias_search_text gin_bigm_ops)" in user_ddl

    assert "idx_chunks_unembedded_end_time" in chunk_indexes
    chunk_ddl = str(
        CreateIndex(chunk_indexes["idx_chunks_unembedded_end_time"]).compile(
            dialect=postgresql.dialect()
        )
    )
    assert "ON dialogue_chunks (end_time DESC, id DESC)" in chunk_ddl
    assert "WHERE embedding IS NULL" in chunk_ddl


def test_llm_types_fail_fast_on_empty_model_and_effective_scorer():
    """纯配置对象构造期即校验模型标识非空（无幽灵默认值），effective_scorer 自动回退主模型。"""
    from src.services.llm_types import (
        ResolvedLLMConfig,
        ResolvedScorerConfig,
        ResolvedVisionConfig,
    )

    with pytest.raises(ValueError, match="主模型标识"):
        ResolvedLLMConfig(model="")
    with pytest.raises(ValueError, match="打分模型标识"):
        ResolvedScorerConfig(model="   ")
    with pytest.raises(ValueError, match="视觉模型标识"):
        ResolvedVisionConfig(mode="adapter", model="")

    cfg = ResolvedLLMConfig(
        model="gemini-2.5-flash",
        api_key="sk-g",
        reasoning_effort="low",
    )
    assert cfg.model == "gemini-2.5-flash"
    eff = cfg.effective_scorer
    assert eff.model == "gemini-2.5-flash"
    assert eff.reasoning_effort == "low"
    assert eff.is_custom is False


@pytest.mark.asyncio
async def test_handle_agent_chat_routes_distinct_per_chat_configs(fake_redis, enc_key):
    """不同群聊调用 handle_agent_chat 时，均按各自解析出的 ResolvedLLMConfig 透传给 agent_service.chat。"""
    prov = _make_provider(pid=1, name="DeepSeek", api_base="https://api.deepseek.com/v1")
    global_mdl = _make_model(mid=1, provider=prov, model_key="deepseek-chat")
    custom_mdl = _make_model(mid=2, provider=prov, model_key="deepseek-reasoner", supports_reasoning=True)
    global_row = ChatLLMConfig(chat_id=0, main_model_id=1)
    global_row.main_model = global_mdl
    custom_row = ChatLLMConfig(chat_id=-100222, main_model_id=2, main_reasoning_effort="high")
    custom_row.main_model = custom_mdl

    def _get_llm(_s, cid):
        if cid == -100222:
            return custom_row
        if cid == 0:
            return global_row
        return None

    chat_repo = AsyncMock()
    chat_repo.get_chat.return_value = MagicMock(
        timezone="Asia/Shanghai",
        system_prompt=None,
        agent_daily_limit=1000.0,
        agent_max_concurrency=2,
        agent_user_rate_limit_count=5,
        agent_user_rate_limit_window=600,
    )
    chat_repo.get_llm_config = AsyncMock(side_effect=_get_llm)

    mock_run_agent = AsyncMock(return_value=AgentChatResponse("ok"))

    def _make_msg(chat_id: int, msg_id: int):
        m = MagicMock()
        m.chat.type = "supergroup"
        m.chat.id = chat_id
        m.chat.title = f"Group {chat_id}"
        m.chat.username = None
        m.message_id = msg_id
        m.text = "@test_bot hi"
        m.caption = None
        m.reply_to_message = None
        m.photo = None
        m.from_user = MagicMock(id=101, full_name="Alice", username="alice", is_bot=False)
        m.bot = AsyncMock()
        m.bot.me.return_value = MagicMock(id=999, username="test_bot", full_name="Test Bot", is_bot=True)
        return m

    with (
        patch("src.bot.handlers.chat.safe_send_message", new=AsyncMock(return_value=[])),
        patch("src.bot.handlers.chat._keep_typing_alive", new=AsyncMock()),
        patch("src.bot.handlers.chat_helpers.memory_service.build_working_memory", new=AsyncMock(return_value=[])),
        patch("src.bot.handlers.chat.agent_service.chat", mock_run_agent),
    ):
        await handle_agent_chat(
            message=_make_msg(-100111, 1),
            session_factory=FakeSessionFactory(),
            chat_repo=chat_repo,
            llm_repo=AsyncMock(),
            redis_client=fake_redis,
        )
        await handle_agent_chat(
            message=_make_msg(-100222, 2),
            session_factory=FakeSessionFactory(),
            chat_repo=chat_repo,
            llm_repo=AsyncMock(),
            redis_client=fake_redis,
        )

    assert mock_run_agent.await_count == 2
    cfg1 = mock_run_agent.call_args_list[0].kwargs["llm_config"]
    cfg2 = mock_run_agent.call_args_list[1].kwargs["llm_config"]
    assert cfg1.model == "deepseek-chat" and cfg1.is_custom is False
    assert cfg2.model == "deepseek-reasoner" and cfg2.is_custom is True and cfg2.reasoning_effort == "high"


@pytest.mark.asyncio
async def test_slot_model_picker_pagination(enc_key):
    """超过 8 个模型时模型点选列表自动分页。"""
    prov = _make_provider()
    models = [_make_model(mid=i + 1, provider=prov) for i in range(10)]
    l_repo = AsyncMock()
    l_repo.list_models.return_value = models
    l_repo.get_binding.return_value = None

    cb_p2 = _make_cb("adm:llmslot:-100123:main:1")
    await cb_llm_slot_picker(cb_p2, AsyncMock(), FakeSessionFactory(), llm_repository=l_repo)
    kb = cb_p2.message.edit_text.call_args.kwargs["reply_markup"]
    cbs = [b.callback_data for row in kb.inline_keyboard for b in row]
    assert "adm:llmbind:-100123:main:9" in cbs
    assert "adm:llmbind:-100123:main:10" in cbs
    assert "adm:llmbind:-100123:main:1" not in cbs
    assert "adm:llmslot:-100123:main:0" in cbs
