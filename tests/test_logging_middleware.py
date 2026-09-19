import logging
from unittest.mock import AsyncMock, MagicMock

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
    logger = logging.getLogger("aiogram.event")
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
    handler = AsyncMock(return_value="OK")

    dummy_update = Update(update_id=123)

    assert current_update_ctx.get() is None

    async def _check_ctx(event, data):
        assert current_update_ctx.get() is dummy_update
        return "HANDLED"

    res = await middleware(_check_ctx, dummy_update, {})
    assert res == "HANDLED"
    # 离开后重置
    assert current_update_ctx.get() is None
