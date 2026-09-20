from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.userbot.listener import TelethonUserbotListener


@pytest.mark.asyncio
async def test_userbot_listener_routing(fake_redis):
    # 模拟 Telethon 客户端
    mock_client = MagicMock()
    mock_client.is_connected.return_value = True
    mock_client.start = AsyncMock()

    # 捕获注册的事件处理函数
    registered_handlers = []

    def fake_on(event_pattern):
        def decorator(func):
            registered_handlers.append(func)
            return func
        return decorator

    mock_client.on = fake_on

    listener = TelethonUserbotListener(
        redis_client=fake_redis,
        stream_key="tg:stream:messages",
        client=mock_client,
    )

    await listener.start()
    assert len(registered_handlers) == 1
    on_new_message = registered_handlers[0]

    # 情况 1：群聊未配置为 userbot，应被忽略
    event_ignored = MagicMock()
    event_ignored.is_group = True
    event_ignored.is_channel = False
    event_ignored.chat_id = -100111

    await on_new_message(event_ignored)
    assert "tg:stream:messages" not in fake_redis.streams

    # 情况 2：群聊设置为 userbot 导入源且已激活，正常捕获并推入 Redis Stream
    chat_id = -100222
    await fake_redis.set(f"tg:chat:{chat_id}:is_active", "1")
    await fake_redis.set(f"tg:chat:{chat_id}:source", "userbot")

    event_captured = MagicMock()
    event_captured.is_group = True
    event_captured.is_channel = False
    event_captured.chat_id = chat_id
    event_captured.id = 8888
    event_captured.sender_id = 999
    event_captured.reply_to_msg_id = None
    event_captured.raw_text = "Message from external bot"
    event_captured.photo = None
    event_captured.document = None
    event_captured.voice = None
    event_captured.date = datetime(2026, 9, 18, 14, 0, 0)
    event_captured.chat.title = "Bot Group"

    sender_mock = MagicMock()
    sender_mock.first_name = "ThirdParty"
    sender_mock.last_name = "Bot"
    sender_mock.username = "tp_bot"
    sender_mock.bot = True
    event_captured.get_sender = AsyncMock(return_value=sender_mock)

    await on_new_message(event_captured)

    assert "tg:stream:messages" in fake_redis.streams
    assert len(fake_redis.streams["tg:stream:messages"]) == 1
    _, fields = fake_redis.streams["tg:stream:messages"][0]
    assert fields["chat_id"] == str(chat_id)
    assert fields["text"] == "Message from external bot"
    assert fields["is_bot"] == "1"
    assert fields["is_self"] == "0"
    assert '"is_external_bot": true' in fields["media_meta"].lower()
