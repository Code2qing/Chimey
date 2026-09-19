from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.workers.chunker_worker import ChunkerWorker


@pytest.mark.asyncio
async def test_chunker_capacity_trigger():
    chat_id = -100123

    # 模拟返回未切片消息数量为 25 条（触发容量上限）
    mock_session = AsyncMock()
    mock_session.add = MagicMock()
    mock_session.execute = AsyncMock()
    mock_session.commit = AsyncMock()

    # 构造 25 条测试 Message 对象
    messages = []
    for i in range(25):
        m = MagicMock()
        m.id = i + 1
        m.chat_id = chat_id
        m.message_id = 1000 + i
        m.full_name = f"User_{i}"
        m.username = f"user_{i}"
        m.text = "Hello " * 20
        m.created_at = datetime(2026, 9, 18, 10, i, 0, tzinfo=UTC)
        m.chunked = False
        messages.append(m)

    # 模拟 SQL 查询结果：
    # 第一次查询返回 (25, latest_msg_time)
    # 第二次查询返回 25 条 Message 对象
    count_result = MagicMock()
    count_result.fetchone.return_value = (25, messages[-1].created_at)

    messages_result = MagicMock()
    messages_result.scalars.return_value.all.return_value = messages

    # execute 调用顺序：
    # 1. count & latest_time
    # 2. fetch batch messages
    # 3. execute update messages chunked=True
    chat_result = MagicMock(scalar_one_or_none=MagicMock(return_value=None))
    update_result = MagicMock()
    mock_session.execute.side_effect = [count_result, messages_result, chat_result, update_result]

    class SessionContext:
        async def __aenter__(self):
            return mock_session

        async def __aexit__(self, exc_type, exc_val, exc_tb):
            pass

    session_factory = MagicMock(return_value=SessionContext())

    mock_embedding = AsyncMock()
    mock_embedding.get_embedding = AsyncMock(return_value=[0.1] * 1024)

    worker = ChunkerWorker(
        session_factory=session_factory,
        embedding_service=mock_embedding,
    )

    created = await worker.process_chat_chunks(chat_id)

    assert created == 1
    # 整个分块只调用一次 embedding 接口
    mock_embedding.get_embedding.assert_called_once()
    # 验证 session.commit 被调用
    mock_session.commit.assert_called_once()


@pytest.mark.asyncio
async def test_chunker_long_text_truncation():
    chat_id = -100123

    mock_session = AsyncMock()
    mock_session.add = MagicMock()
    mock_session.execute = AsyncMock()
    mock_session.commit = AsyncMock()

    # 制造一条超过 500 字符的超长消息
    long_text = "A" * 800
    messages = []
    for i in range(25):
        m = MagicMock()
        m.id = i + 1
        m.chat_id = chat_id
        m.message_id = 1000 + i
        m.full_name = "User_0"
        m.username = "user_0"
        m.text = long_text if i == 0 else "Normal text"
        m.created_at = datetime(2026, 9, 18, 10, i, 0, tzinfo=UTC)
        m.chunked = False
        messages.append(m)

    count_result = MagicMock()
    count_result.fetchone.return_value = (25, messages[-1].created_at)

    messages_result = MagicMock()
    messages_result.scalars.return_value.all.return_value = messages

    chat_result = MagicMock(scalar_one_or_none=MagicMock(return_value=None))
    mock_session.execute.side_effect = [count_result, messages_result, chat_result, MagicMock()]

    class SessionContext:
        async def __aenter__(self):
            return mock_session

        async def __aexit__(self, exc_type, exc_val, exc_tb):
            pass

    session_factory = MagicMock(return_value=SessionContext())
    mock_embedding = AsyncMock()
    mock_embedding.get_embedding = AsyncMock(return_value=[0.1] * 1024)

    worker = ChunkerWorker(
        session_factory=session_factory,
        embedding_service=mock_embedding,
    )

    created = await worker.process_chat_chunks(chat_id)
    assert created == 1

    # 验证传递给 embedding 的 raw_content 包含了截断标记 "...[已截断]"
    embedded_content = mock_embedding.get_embedding.call_args[0][0]
    assert "...[已截断]" in embedded_content
