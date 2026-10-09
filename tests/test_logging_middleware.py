import logging
from unittest.mock import MagicMock

import pytest
from aiogram.types import Chat, Message, Update, User

from src.bot.middlewares.logging import (
    AiogramEventLogFilter,
    UpdateLoggingMiddleware,
    current_update_ctx,
    extract_update_info,
    setup_event_logger,
)


def test_extract_update_info_message():
    chat = Chat(id=-1001234567, type="supergroup", title="吃喝玩乐交流群")
    user = User(id=88889999, is_bot=False, first_name="小鱼", username="drm_fish")
    msg = Message(message_id=10, date=123456, chat=chat, from_user=user, text="今天吃什么？")
    update = Update(update_id=41621099, message=msg)

    info = extract_update_info(update)
    assert "type=message" in info
    assert "chat=-1001234567(吃喝玩乐交流群)" in info
    assert "user=88889999(@drm_fish)" in info
    assert 'text="今天吃什么？"' in info


def test_aiogram_event_log_filter():
    setup_event_logger()

    chat = Chat(id=-100999, type="group", title="测试群")
    user = User(id=111222, is_bot=False, first_name="张三", full_name="张三丰")
    msg = Message(message_id=1, date=123456, chat=chat, from_user=user, text="Hello World")
    update = Update(update_id=5555, message=msg)

    # 模拟在 Context 中
    token = current_update_ctx.set(update)
    try:
        record = logging.LogRecord(
            name="aiogram.event",
            level=logging.INFO,
            pathname="",
            lineno=0,
            msg="Update id=%s is %s. Duration %d ms by bot id=%d",
            args=(5555, "not handled", 120, 8679145713),
            exc_info=None,
        )
        filter_instance = AiogramEventLogFilter()
        assert filter_instance.filter(record) is True
        formatted = record.getMessage()
        assert "Update id=5555" in formatted
        assert "chat=-100999(测试群)" in formatted
        assert "user=111222" in formatted
        assert "is not handled. Duration 120 ms by bot id=8679145713" in formatted
    finally:
        current_update_ctx.reset(token)


@pytest.mark.asyncio
async def test_update_logging_middleware_lifecycle():
    middleware = UpdateLoggingMiddleware()

    dummy_update = Update(update_id=123)

    assert current_update_ctx.get() is None

    async def _check_ctx(event, data):
        assert current_update_ctx.get() is dummy_update
        return "HANDLED"

    res = await middleware(_check_ctx, dummy_update, {})
    assert res == "HANDLED"
    # 离开后重置
    assert current_update_ctx.get() is None


@pytest.mark.asyncio
async def test_feed_update_full_lifecycle_logging(caplog):
    # 模拟真实 Dispatcher feed_update 过程
    from aiogram import Bot, Dispatcher

    setup_event_logger()

    dp = Dispatcher()
    dp.update.outer_middleware(UpdateLoggingMiddleware())

    mock_bot = MagicMock(spec=Bot)
    mock_bot.id = 999888777

    chat = Chat(id=-100888, type="supergroup", title="全生命周期测试群")
    user = User(id=777666, is_bot=False, first_name="李四", username="lisi_test")
    msg = Message(message_id=99, date=123456, chat=chat, from_user=user, text="端到端测试消息")
    update = Update(update_id=99999, message=msg)

    with caplog.at_level(logging.INFO, logger="aiogram.event"):
        await dp.feed_update(bot=mock_bot, update=update)

    # 验证 caplog 中的日志确实被拦截并改写成功
    matching_records = [r for r in caplog.records if r.name == "aiogram.event" and "99999" in r.getMessage()]
    assert len(matching_records) >= 1
    log_msg = matching_records[0].getMessage()
    assert "Update id=99999" in log_msg
    assert "chat=-100888(全生命周期测试群)" in log_msg
    assert "user=777666(@lisi_test)" in log_msg
    assert 'text="端到端测试消息"' in log_msg
    assert "is not handled" in log_msg


def test_extract_update_info_private_chat_skips_text_preview():
    """私聊不记录 text 预览：超管可能在私聊发送 API Key，预览会落进持久化日志"""
    chat = Chat(id=123456, type="private", first_name="Mike")
    user = User(id=123456, is_bot=False, first_name="Mike")
    msg = Message(
        message_id=1,
        date=123456,
        chat=chat,
        from_user=user,
        text="sk-super-secret-api-key-12345",
    )
    update = Update(update_id=7777, message=msg)

    info = extract_update_info(update)
    assert "sk-super-secret-api-key-12345" not in info
    assert "text=" not in info
    assert "chat=123456" in info
