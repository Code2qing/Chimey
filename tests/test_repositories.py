from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.db.repositories.chat import ChatRepository
from src.db.repositories.chunk import DialogueChunkRepository
from src.db.repositories.message import MessageRepository


@pytest.mark.asyncio
async def test_chat_repository_operations():
    repo = ChatRepository()
    mock_session = AsyncMock()

    # 模拟 get_chat
    chat_obj = MagicMock(chat_id=123, title="Test Group", timezone="Asia/Shanghai")
    mock_session.execute.return_value = MagicMock(scalar_one_or_none=MagicMock(return_value=chat_obj))

    chat = await repo.get_chat(mock_session, 123)
    assert chat.chat_id == 123

    # 模拟 upsert_chats_batch
    await repo.upsert_chats_batch(mock_session, [{"chat_id": 123, "title": "New Title"}])
    assert mock_session.execute.call_count >= 2

    # 模拟 update_timezone
    await repo.update_timezone(mock_session, 123, "UTC")

    # 模拟 update_system_prompt
    await repo.update_system_prompt(mock_session, 123, "Custom prompt")

    # 模拟 update_ingestion_source
    await repo.update_ingestion_source(mock_session, 123, "userbot")

    # 模拟 get_chat_stats
    count_msg_res = MagicMock(scalar=MagicMock(return_value=50))
    count_chunk_res = MagicMock(scalar=MagicMock(return_value=5))
    mock_session.execute.side_effect = [
        MagicMock(scalar_one_or_none=MagicMock(return_value=chat_obj)),
        count_msg_res,
        count_chunk_res,
    ]
    stats = await repo.get_chat_stats(mock_session, 123)
    assert stats["message_count"] == 50
    assert stats["chunk_count"] == 5


@pytest.mark.asyncio
async def test_message_repository_operations():
    repo = MessageRepository()
    mock_session = AsyncMock()

    # bulk_insert_idempotent
    await repo.bulk_insert_idempotent(mock_session, [{"chat_id": 123, "message_id": 1}])
    mock_session.execute.assert_called_once()

    # get_reply_tree
    row1 = MagicMock(id=1, message_id=10, full_name="Alice", text="Root", created_at=datetime.now(UTC), is_bot=False, is_self=False)
    mock_session.execute.return_value = MagicMock(fetchall=MagicMock(return_value=[row1]))
    tree = await repo.get_reply_tree(mock_session, 123, 10)
    assert len(tree) == 1
    assert tree[0]["speaker"] == "Alice"
    assert tree[0]["is_bot"] is False
    assert tree[0]["is_self"] is False

    # get_recent_messages
    msg1 = MagicMock(id=1, message_id=10, full_name="Alice", username="alice", text="Recent", created_at=datetime.now(UTC), is_bot=False, is_self=False)
    mock_session.execute.return_value = MagicMock(scalars=MagicMock(return_value=MagicMock(all=MagicMock(return_value=[msg1]))))
    recent = await repo.get_recent_messages(mock_session, 123, 10)
    assert len(recent) == 1

    # mark_messages_chunked
    await repo.mark_messages_chunked(mock_session, [1, 2, 3])

    # get_unchunked_chat_ids
    mock_session.execute.return_value = MagicMock(fetchall=MagicMock(return_value=[(123,), (456,)]))
    cids = await repo.get_unchunked_chat_ids(mock_session)
    assert cids == [123, 456]


@pytest.mark.asyncio
async def test_chunk_repository_operations():
    repo = DialogueChunkRepository()
    mock_session = AsyncMock()
    mock_session.add = MagicMock()

    # create_chunk
    chunk = await repo.create_chunk(
        session=mock_session,
        chat_id=123,
        raw_content="Content",
        start_message_id=1,
        end_message_id=10,
        start_time=datetime.now(UTC),
        end_time=datetime.now(UTC),
        embedding=[0.1] * 1024,
    )
    assert chunk.chat_id == 123
    mock_session.add.assert_called_once_with(chunk)

    # vector_search
    row1 = MagicMock(id=1, raw_content="Chunk 1", start_time=datetime.now(UTC), end_time=datetime.now(UTC))
    mock_session.execute.return_value = MagicMock(fetchall=MagicMock(return_value=[row1]))
    vec_res = await repo.vector_search(mock_session, 123, [0.1] * 1024, limit=5)
    assert len(vec_res) == 1

    # trgm_search
    mock_session.execute.return_value = MagicMock(fetchall=MagicMock(return_value=[row1]))
    trgm_res = await repo.trgm_search(mock_session, 123, "query", limit=5)
    assert len(trgm_res) == 1

    # count_chunks_by_chat
    mock_session.execute.return_value = MagicMock(scalar=MagicMock(return_value=12))
    cnt = await repo.count_chunks_by_chat(mock_session, 123)
    assert cnt == 12


@pytest.mark.asyncio
async def test_message_repository_get_unchunked_chat_ids_with_start_time():
    """测试 get_unchunked_chat_ids 携带 start_time 过滤条件"""
    repo = MessageRepository()
    mock_session = AsyncMock()
    mock_res = MagicMock()
    mock_res.fetchall.return_value = [(-100111,), (-100222,)]
    mock_session.execute.return_value = mock_res

    cutoff = datetime(2026, 9, 1, 0, 0, 0, tzinfo=UTC)
    chat_ids = await repo.get_unchunked_chat_ids(mock_session, start_time=cutoff)

    assert chat_ids == [-100111, -100222]
    mock_session.execute.assert_called_once()
    # 验证执行的 SQL 包含条件
    stmt = mock_session.execute.call_args[0][0]
    compiled_sql = str(stmt)
    assert "messages.chunked IS false" in compiled_sql
    assert "messages.created_at >=" in compiled_sql

