from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.services.ingestion import IngestionService, push_message_to_stream


@pytest.mark.asyncio
async def test_ingestion_service_push_message():
    mock_redis = AsyncMock()
    service = IngestionService(redis_client=mock_redis, stream_key="tg:test:stream")

    event = MagicMock()
    event.chat.id = -100987654
    event.chat.title = "Service Test Group"
    event.message_id = 555
    event.from_user.id = 111
    event.from_user.username = "user1"
    event.from_user.full_name = "User One"
    event.from_user.is_bot = False
    event.reply_to_message = None
    event.text = "Hello via IngestionService"
    event.caption = None
    event.photo = None
    event.document = None
    event.voice = None
    event.sticker = None
    event.video = None
    event.forward_origin = None
    event.date = datetime(2026, 9, 18, 15, 0, 0)

    stream_data = await service.push_message_to_stream(event)

    mock_redis.xadd.assert_called_once()
    key, fields = mock_redis.xadd.call_args[0]
    assert key == "tg:test:stream"
    assert fields["chat_id"] == "-100987654"
    assert fields["message_id"] == "555"
    assert fields["text"] == "Hello via IngestionService"
    assert fields["is_self"] == "0"
    assert fields["is_bot"] == "0"
    assert stream_data == fields


@pytest.mark.asyncio
async def test_push_message_to_stream_helper_with_self():
    mock_redis = AsyncMock()

    event = MagicMock()
    event.chat.id = -100987654
    event.chat.title = "Service Test Group"
    event.message_id = 556
    event.from_user.id = 999
    event.from_user.username = "memoflow_bot"
    event.from_user.full_name = "Memoflow"
    event.from_user.is_bot = True
    event.reply_to_message = None
    event.text = "Bot answer via helper"
    event.caption = None
    event.photo = None
    event.document = None
    event.voice = None
    event.sticker = None
    event.video = None
    event.forward_origin = None
    event.date = datetime(2026, 9, 18, 15, 1, 0)

    stream_data = await push_message_to_stream(
        redis_client=mock_redis,
        message=event,
        stream_key="tg:custom:stream",
        is_self=True,
        reply_to_message_id=555,
    )

    mock_redis.xadd.assert_called_once()
    key, fields = mock_redis.xadd.call_args[0]
    assert key == "tg:custom:stream"
    assert fields["message_id"] == "556"
    assert fields["reply_to_message_id"] == "555"
    assert fields["is_self"] == "1"
    assert fields["is_bot"] == "1"
    assert stream_data["text"] == "Bot answer via helper"


@pytest.mark.asyncio
async def test_push_message_to_stream_helper_with_text_override():
    mock_redis = AsyncMock()

    event = MagicMock()
    event.chat.id = -100987654
    event.chat.title = "Service Test Group"
    event.message_id = 557
    event.from_user.id = 999
    event.from_user.username = "memoflow_bot"
    event.from_user.full_name = "Memoflow"
    event.from_user.is_bot = True
    event.reply_to_message = None
    event.text = "Rendered Plain Text"
    event.caption = None
    event.photo = None
    event.document = None
    event.voice = None
    event.sticker = None
    event.video = None
    event.forward_origin = None
    event.date = datetime(2026, 9, 18, 15, 2, 0)

    stream_data = await push_message_to_stream(
        redis_client=mock_redis,
        message=event,
        stream_key="tg:custom:stream",
        is_self=True,
        text_override="**Markdown Original Text**",
    )

    mock_redis.xadd.assert_called_once()
    _, fields = mock_redis.xadd.call_args[0]
    assert fields["text"] == "**Markdown Original Text**"
    assert stream_data["text"] == "**Markdown Original Text**"
