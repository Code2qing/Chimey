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

    # 模拟 update_is_active 与 update_proactive_config
    await repo.update_is_active(mock_session, 123, True)
    await repo.update_proactive_config(mock_session, 123, proactive_enabled=True)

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
async def test_chat_repository_upsert_preserves_title():
    repo = ChatRepository()
    mock_session = AsyncMock()

    # 1. 模拟群已存在且有真实标题，当执行 update_is_active (未传 title 或 title 为 None) 时
    # 验证 on_conflict_do_update 不会把 title 放入 update_values_to_set，从而保护原有群标题
    await repo.update_is_active(mock_session, 123, True)
    last_stmt = mock_session.execute.call_args[0][0]
    updated_cols = [x[0] for x in last_stmt._post_values_clause.update_values_to_set]
    assert "title" not in updated_cols
    assert "is_active" in updated_cols

    # 2. 模拟 update_system_prompt 时同样不覆盖 title
    await repo.update_system_prompt(mock_session, 123, "New Prompt")
    last_stmt2 = mock_session.execute.call_args[0][0]
    updated_cols2 = [x[0] for x in last_stmt2._post_values_clause.update_values_to_set]
    assert "title" not in updated_cols2
    assert "system_prompt" in updated_cols2

    # 3. 若显式传入了真实新群名（非默认的 "Telegram Group"），则允许更新 title
    await repo.upsert_chat(mock_session, 123, title="Awesome New Group", is_active=True)
    last_stmt3 = mock_session.execute.call_args[0][0]
    updated_cols3 = [x[0] for x in last_stmt3._post_values_clause.update_values_to_set]
    assert "title" in updated_cols3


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
    assert recent[0]["speaker"] == "Alice"
    assert recent[0]["is_bot"] is False
    assert recent[0]["is_self"] is False

    # search_chat_history with after_message_id & before_message_id
    mock_session.execute.return_value = MagicMock(fetchall=MagicMock(return_value=[]))
    await repo.search_chat_history(
        session=mock_session,
        chat_id=123,
        start_time="2026-09-18T00:00:00+08:00",
        end_time="2026-09-18T23:59:59+08:00",
        after_message_id=50,
    )
    stmt = mock_session.execute.call_args[0][0]
    assert "message_id >" in str(stmt)

    await repo.search_chat_history(
        session=mock_session,
        chat_id=123,
        start_time="2026-09-18T00:00:00+08:00",
        end_time="2026-09-18T23:59:59+08:00",
        before_message_id=100,
    )
    stmt2 = mock_session.execute.call_args[0][0]
    assert "message_id <" in str(stmt2)


@pytest.mark.asyncio
async def test_chunk_repository_operations():
    repo = DialogueChunkRepository()
    mock_session = AsyncMock()

    # create_chunk
    mock_session.flush = AsyncMock()
    mock_session.add = MagicMock()

    chunk = await repo.create_chunk(
        mock_session,
        chat_id=123,
        start_message_id=1,
        end_message_id=10,
        start_time=datetime.now(UTC),
        end_time=datetime.now(UTC),
        participant_user_ids=[101, 102],
        raw_content="[2026-03-31 10:00:00] Alice: Hello",
        embedding=[0.1] * 1024,
    )
    assert chunk.chat_id == 123
    mock_session.add.assert_called_once()

    # trgm_search (验证无 ORDER BY similarity，快速布尔召回)
    fake_row = MagicMock(id=1, raw_content="西瓜大王在这里", start_time=datetime.now(UTC), end_time=datetime.now(UTC))
    mock_session.execute.return_value = MagicMock(fetchall=MagicMock(return_value=[fake_row]))

    results = await repo.trgm_search(
        mock_session,
        chat_id=123,
        query="西瓜大王",
        limit=10,
        alias_names=["瓜王"],
        participant_user_id=101,
        start_time=datetime.now(UTC),
        end_time=datetime.now(UTC),
    )
    assert len(results) == 1
    sql_stmt = str(mock_session.execute.call_args[0][0])
    assert "ORDER BY similarity" not in sql_stmt
    assert "raw_content ILIKE :kw" in sql_stmt
    assert "LIMIT :limit" in sql_stmt
