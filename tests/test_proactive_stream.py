from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.db.models import Chat
from src.services.proactive.radar import ProactiveRadar
from src.services.proactive.state import ProactiveStateManager
from src.services.proactive.system_one import SystemOneDecision
from src.workers.ingestion_worker import StreamIngestionWorker
from src.workers.proactive_stream import ProactiveStreamEvaluator
from tests.conftest import FakeSessionFactory


def _make_chat(chat_id: int = -100999, **overrides) -> Chat:
    defaults = {
        "chat_id": chat_id,
        "title": "Dev Chat",
        "is_active": True,
        "proactive_enabled": True,
        "proactive_mode": "all",
        "proactive_cooldown_utility": 1800,
        "proactive_cooldown_banter": 7200,
        "proactive_min_message_gap": 1,
        "proactive_max_daily_banter": 3,
        "proactive_quiet_hours": None,
        "timezone": "Asia/Shanghai",
        "bot_id": 8888,
    }
    defaults.update(overrides)
    return Chat(**defaults)


def _stream_msg(
    chat_id: int = -100999,
    message_id: int = 100,
    user_id: int = 10,
    text: str = "请问这个报错怎么排查？",
    **overrides,
) -> dict[str, str]:
    fields = {
        "chat_id": str(chat_id),
        "chat_title": "Dev Chat",
        "message_id": str(message_id),
        "user_id": str(user_id),
        "username": f"u{user_id}",
        "full_name": f"User{user_id}",
        "reply_to_message_id": "",
        "text": text,
        "media_type": "text",
        "media_meta": "{}",
        "created_at": datetime.now(UTC).isoformat(),
        "is_bot": "0",
        "is_self": "0",
        "is_invocation": "0",
        "bot_id": "8888",
    }
    fields.update(overrides)
    return fields


def _make_evaluator(fake_redis, chat: Chat, sys_one=None):
    mock_session = AsyncMock()
    mock_res = MagicMock()
    mock_res.scalars.return_value.first.return_value = chat
    mock_session.execute = AsyncMock(return_value=mock_res)
    # get_chat uses session.get or scalars().first(); patch default_chat_repo.get_chat via chat_status or cache
    state = ProactiveStateManager(fake_redis)
    radar = ProactiveRadar(state, system_one_client=sys_one, utility_delay_seconds=60.0)
    evaluator = ProactiveStreamEvaluator(
        redis_client=fake_redis,
        session_factory=FakeSessionFactory(mock_session),
        state_manager=state,
        radar=radar,
    )
    return evaluator, state


@pytest.mark.asyncio
async def test_stream_evaluator_skips_history_on_setup_and_coexists_with_ingestion_worker(fake_redis):
    """消费组从 `$` 启动跳过存量历史消息，且与 db_ingest_group 互不干扰。"""
    chat_id = -100999
    chat = _make_chat(chat_id=chat_id)
    await fake_redis.set(f"tg:chat:{chat_id}:msg_counter_init", "1")
    await fake_redis.set(f"tg:proactive:msg_counter:{chat_id}", "5")

    # 预先写入一条旧消息（早于 proactive_radar_group 创建）
    await fake_redis.xadd("tg:stream:messages", _stream_msg(chat_id=chat_id, message_id=1))

    sys_one = AsyncMock()
    sys_one.is_configured = False
    evaluator, _state = _make_evaluator(fake_redis, chat, sys_one=sys_one)

    from unittest.mock import patch

    with patch(
        "src.bot.utils.chat_status.default_chat_repo.get_chat",
        new_callable=AsyncMock,
        return_value=chat,
    ):
        await evaluator.setup_group()
        # 存量历史消息不触发主动搭话
        assert await evaluator.consume_once() == 0

        # 写入新消息后：db_ingest_group 和 proactive_radar_group 各自独立消费
        await fake_redis.xadd("tg:stream:messages", _stream_msg(chat_id=chat_id, message_id=2))
        assert await evaluator.consume_once() == 1

    # 入库 worker 仍可正常读取全部 2 条消息
    mock_db = AsyncMock()
    mock_res = MagicMock()
    mock_res.scalars.return_value.all.return_value = []
    mock_db.execute = AsyncMock(return_value=mock_res)
    ingest_worker = StreamIngestionWorker(
        redis_client=fake_redis,
        session_factory=FakeSessionFactory(mock_db),
        stream_key="tg:stream:messages",
    )
    assert await ingest_worker.process_batch(count=10) == 2


@pytest.mark.asyncio
async def test_stream_evaluator_stage0_filters_and_utility_debounce(fake_redis):
    """验证 Stage 0 过滤（唤醒、贴纸、转发、过期积压）及 utility 入队防抖避免连发重复调模型。"""
    chat_id = -100999
    chat = _make_chat(chat_id=chat_id, proactive_min_message_gap=1)
    await fake_redis.set(f"tg:proactive:msg_counter:{chat_id}", "10")

    sys_one = AsyncMock()
    sys_one.is_configured = True
    sys_one.evaluate_utility.return_value = SystemOneDecision(
        matched=True, choice="utility", utility_prob=0.88
    )
    evaluator, state = _make_evaluator(fake_redis, chat, sys_one=sys_one)

    from unittest.mock import patch

    with patch(
        "src.bot.utils.chat_status.default_chat_repo.get_chat",
        new_callable=AsyncMock,
        return_value=chat,
    ):
        # 1. 显式唤醒、贴纸、转发、超龄消息全部被 Stage 0 拦下
        assert await evaluator.evaluate_message(_stream_msg(message_id=10, is_invocation="1")) is False
        assert await evaluator.evaluate_message(
            _stream_msg(message_id=11, media_type="sticker", text="[贴纸: 😂]")
        ) is False
        assert await evaluator.evaluate_message(
            _stream_msg(message_id=12, media_meta='{"forward_origin": "user"}')
        ) is False
        old_ts = (datetime.now(UTC) - timedelta(seconds=600)).isoformat()
        assert await evaluator.evaluate_message(_stream_msg(message_id=13, created_at=old_ts)) is False
        sys_one.evaluate_utility.assert_not_awaited()

        # 2. 先来一条普通上下文闲聊（正则未中、System-One 判 chat）
        sys_one.evaluate_utility.return_value = SystemOneDecision(
            matched=False, choice="chat", utility_prob=0.10
        )
        assert await evaluator.evaluate_message(
            _stream_msg(message_id=14, user_id=20, text="刚升级完 postgresql 16")
        ) is False

        # 3. 下一条隐晦求助（正则未中 -> System-One 兜底携带上文命中）
        sys_one.evaluate_utility.return_value = SystemOneDecision(
            matched=True, choice="utility", utility_prob=0.91
        )
        assert await evaluator.evaluate_message(
            _stream_msg(message_id=15, user_id=21, text="我这边一直报权限不对卡住了")
        ) is True
        assert sys_one.evaluate_utility.await_count == 2
        last_call = sys_one.evaluate_utility.await_args_list[-1]
        assert last_call.kwargs["recent_messages"] == ["User20: 刚升级完 postgresql 16"]
        assert await state.is_utility_pending(chat_id) is True

        # 4. 群友紧接着再补充一条求助，受 utility pending 防抖拦截，不再重复调用 System-One 也不重复入队
        assert await evaluator.evaluate_message(
            _stream_msg(message_id=16, user_id=21, text="请问怎么改 pg_hba 啊？")
        ) is False
        assert sys_one.evaluate_utility.await_count == 2
        assert await fake_redis.zcard(ProactiveStateManager.DELAYED_QUEUE_KEY) == 1
