"""验证测试期间 Redis 全局离线隔离及管理面板 Handler 对 redis_client 的全链路透传。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import redis.asyncio as aioredis

import src.db.redis as db_redis
from src.bot.handlers.admin.bots import cb_admin_chat_bot_set
from src.bot.handlers.admin.panel import cb_chat_menu, cb_toggle_active, cb_toggle_source
from src.bot.handlers.admin.proactive import cb_proactive_mode, cb_proactive_toggle
from src.bot.handlers.admin.prompt import cb_prompt_clear, handle_prompt_input
from src.bot.handlers.admin.timezone import cb_set_timezone, handle_custom_timezone_input
from tests.conftest import FakeSessionFactory


def _make_chat():
    return SimpleNamespace(
        chat_id=-100456, title="隔离测试群", is_active=True, timezone="Asia/Shanghai",
        ingestion_source="bot", system_prompt=None, proactive_enabled=False,
        proactive_mode="all", proactive_cooldown_utility=600, proactive_cooldown_banter=1800,
        proactive_min_message_gap=5, proactive_max_daily_banter=5, proactive_quiet_hours=None,
        proactive_negative_feedback_count=0, agent_max_concurrency=2, agent_daily_limit=60.0,
        agent_daily_question_limit=0, agent_user_rate_limit_count=5,
        agent_user_rate_limit_window=60, bot_id=1001,
    )


def _make_cb(data: str):
    cb = MagicMock()
    cb.data = data
    cb.answer = AsyncMock()
    cb.message = MagicMock()
    cb.message.edit_text = AsyncMock()
    cb.bot = AsyncMock()
    return cb


def _make_msg(mock_bot, text: str):
    msg = MagicMock()
    msg.bot = mock_bot
    msg.chat.id = 123
    msg.message_id = 10
    msg.text = text
    return msg


def _make_repo():
    repo = AsyncMock()
    repo.get_chat.return_value = _make_chat()
    repo.get_chat_message_counts.return_value = {"message_count": 0, "chunk_count": 0}
    return repo


@pytest.mark.asyncio
async def test_conftest_blocks_real_redis_connect_and_provides_fakes(fake_redis):
    r1 = db_redis.get_redis_client()
    r2 = db_redis.create_redis_client()
    assert isinstance(r1, type(fake_redis))
    assert isinstance(r2, type(fake_redis))
    assert r1 is db_redis.get_redis_client()
    assert r1 is not r2
    client = aioredis.from_url("redis://localhost:6379/0")
    try:
        with pytest.raises(AssertionError, match="禁止连接真实 Redis"):
            await client.ping()
    finally:
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("handler_name", "cb_data", "expected_spy"),
    [
        ("menu", "adm:menu:-100456", "flow"),
        ("toggle_active", "adm:toggle_active:-100456", "flow"),
        ("toggle_source", "adm:toggle_source:-100456", None),
        ("pro_toggle", "adm:pro_toggle:-100456", "proactive"),
        ("pmode", "adm:pmode:-100456:utility_only", "proactive"),
        ("settz", "adm:settz:-100456:UTC", "invalidate"),
        ("prompt_clear", "adm:prompt_clear:-100456", "flow"),
    ],
)
async def test_callback_handlers_forward_redis_client_to_menu_stats(
    monkeypatch, fake_redis, handler_name, cb_data, expected_spy
):
    seen_clients = []

    async def spy_flow_stats(redis_client, chat_id, **kwargs):
        seen_clients.append(("flow", redis_client))
        return {"sem_in_use": 0, "daily_used": 0.0, "daily_question_count": 0}

    async def spy_proactive_stats(chat, chat_id, redis_client):
        seen_clients.append(("proactive", redis_client))
        return {
            "is_penalty": False, "in_cd_u": False, "remain_u": 0,
            "in_cd_b": False, "remain_b": 0, "msg_counter": 0,
            "v_msgs": 0, "v_users": 0,
        }

    async def spy_invalidate(redis_client, chat_id):
        seen_clients.append(("invalidate", redis_client))

    monkeypatch.setattr("src.bot.handlers.admin.keyboards.get_flow_control_stats", spy_flow_stats)
    monkeypatch.setattr(
        "src.bot.handlers.admin.proactive.fetch_proactive_runtime_stats", spy_proactive_stats
    )
    monkeypatch.setattr(
        "src.bot.handlers.admin.timezone.invalidate_chat_proactive_config", spy_invalidate
    )
    cb, factory, repo = _make_cb(cb_data), FakeSessionFactory(), _make_repo()
    bot_repo = AsyncMock()
    bot_repo.get_bot.return_value = SimpleNamespace(username="test_bot")
    dispatch = {
        "menu": lambda: cb_chat_menu(cb, AsyncMock(), factory, chat_repo=repo, redis_client=fake_redis),
        "toggle_active": lambda: cb_toggle_active(cb, factory, chat_repo=repo, redis_client=fake_redis),
        "toggle_source": lambda: cb_toggle_source(
            cb, factory, chat_repo=repo, redis_client=fake_redis, bot_repo=bot_repo
        ),
        "pro_toggle": lambda: cb_proactive_toggle(cb, factory, chat_repo=repo, redis_client=fake_redis),
        "pmode": lambda: cb_proactive_mode(cb, factory, chat_repo=repo, redis_client=fake_redis),
        "settz": lambda: cb_set_timezone(
            cb, factory, chat_repo=repo, redis_client=fake_redis, bot_repo=bot_repo
        ),
        "prompt_clear": lambda: cb_prompt_clear(cb, factory, chat_repo=repo, redis_client=fake_redis),
    }
    await dispatch[handler_name]()
    if expected_spy is not None:
        assert seen_clients == [(expected_spy, fake_redis)]
    # M15：各 handler 的 Redis 缓存写必须落到注入的 fake_redis（而非全局/真实
    # client）；只读面板统计、不写状态缓存的 handler 则断言注入端无任何状态写入。
    expected_writes = {
        "menu": {},
        "toggle_active": {"tg:chat:-100456:is_active": "0"},
        "toggle_source": {"tg:chat:-100456:source": "userbot"},
        "pro_toggle": {
            "tg:chat:-100456:proactive_enabled": "1",
            "tg:chat:-100456:proactive_mode": "all",
        },
        "pmode": {"tg:chat:-100456:proactive_mode": "utility_only"},
        "settz": {},
        "prompt_clear": {},
    }[handler_name]
    assert fake_redis.data == expected_writes


@pytest.mark.asyncio
async def test_input_and_bot_set_handlers_forward_redis_client(
    monkeypatch, mock_bot, fake_redis
):
    seen_clients = []

    async def spy_stats(redis_client, chat_id, **kwargs):
        seen_clients.append(("flow", redis_client))
        return {"sem_in_use": 0, "daily_used": 0.0, "daily_question_count": 0}

    async def spy_invalidate(redis_client, chat_id):
        seen_clients.append(("invalidate", redis_client))

    monkeypatch.setattr("src.bot.handlers.admin.keyboards.get_flow_control_stats", spy_stats)
    monkeypatch.setattr(
        "src.bot.handlers.admin.timezone.invalidate_chat_proactive_config", spy_invalidate
    )
    factory, repo, state = FakeSessionFactory(), _make_repo(), AsyncMock()
    bot_repo = AsyncMock()
    bot_repo.get_bot.return_value = SimpleNamespace(username="test_bot")
    state.get_data.return_value = {"panel_chat_id": -100456}
    await handle_custom_timezone_input(
        _make_msg(mock_bot, "UTC"),
        state,
        factory,
        chat_repo=repo,
        redis_client=fake_redis,
        bot_repo=bot_repo,
    )
    await handle_prompt_input(
        _make_msg(mock_bot, "新人设"), state, factory, chat_repo=repo, redis_client=fake_redis
    )
    await cb_admin_chat_bot_set(
        _make_cb("adm:cbot_set:-100456:1002"),
        factory,
        chat_repository=repo,
        redis_client=fake_redis,
        bot_repository=bot_repo,
    )
    assert seen_clients == [("invalidate", fake_redis), ("flow", fake_redis)]
    # M15：两个输入 handler 不写状态缓存；bot_set 的负责 Bot 缓存写
    # 必须落到注入的 fake_redis，且注入端除此之外无任何状态写入
    assert fake_redis.data == {"tg:chat:-100456:bot_id": "1002"}
