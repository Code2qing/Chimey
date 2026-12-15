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
    assert chunk.search_text == "alice hello"
    mock_session.add.assert_called_once()

    # 显式传入 search_text（包括空串 ""）时直接透传，不触发自动分词覆盖
    explicit_chunk = await repo.create_chunk(
        mock_session,
        chat_id=123,
        start_message_id=11,
        end_message_id=12,
        start_time=datetime.now(UTC),
        end_time=datetime.now(UTC),
        raw_content="[2026-03-31 10:00:00] Alice: Hello",
        embedding=[0.1] * 1024,
        search_text="",
    )
    assert explicit_chunk.search_text == ""

    # bm25_search (验证 pg_textsearch BM25 排序召回、显式索引名与 0 分过滤)
    hit_row = MagicMock(
        id=1,
        raw_content="西瓜大王在这里",
        start_time=datetime.now(UTC),
        end_time=datetime.now(UTC),
        bm25_score=-4.25,
    )
    zero_row = MagicMock(
        id=2,
        raw_content="完全不相关的噪音分块",
        start_time=datetime.now(UTC),
        end_time=datetime.now(UTC),
        bm25_score=0.0,
    )
    mock_session.execute.return_value = MagicMock(
        fetchall=MagicMock(return_value=[hit_row, zero_row])
    )

    results = await repo.bm25_search(
        mock_session,
        chat_id=123,
        query="西瓜大王",
        limit=10,
        participant_user_id=101,
        start_time=datetime.now(UTC),
        end_time=datetime.now(UTC),
    )
    assert len(results) == 1
    assert results[0].id == 1
    sql_stmt = str(mock_session.execute.call_args[0][0])
    assert "to_bm25query(:query, 'idx_chunks_search_bm25')" in sql_stmt
    assert "ORDER BY search_text <@> to_bm25query(:query, 'idx_chunks_search_bm25')" in sql_stmt
    assert "participant_user_ids @> ARRAY[:p_uid]::bigint[]" in sql_stmt
    assert "raw_content %" not in sql_stmt
    assert "LIMIT :limit" in sql_stmt

    # 空查询短路返回空列表
    mock_session.execute.reset_mock()
    assert await repo.bm25_search(mock_session, chat_id=123, query="   ") == []
    mock_session.execute.assert_not_called()

    # 无可选过滤条件时也能正常生成 BM25 SQL，且严格过滤 None / 0.0 / 正数 / NaN / bool 得分
    bad_rows = [
        MagicMock(id=10, raw_content="none", bm25_score=None),
        MagicMock(id=11, raw_content="zero", bm25_score=0.0),
        MagicMock(id=12, raw_content="pos", bm25_score=1.5),
        MagicMock(id=13, raw_content="nan", bm25_score=float("nan")),
        MagicMock(id=14, raw_content="bool", bm25_score=True),
        MagicMock(id=15, raw_content="valid", bm25_score=-2.5),
    ]
    mock_session.execute.return_value = MagicMock(fetchall=MagicMock(return_value=bad_rows))
    filtered = await repo.bm25_search(
        mock_session,
        chat_id=123,
        query="  Docker\u3000预算\u00a0优化\n方案  ",
        limit=5,
    )
    assert [r.id for r in filtered] == [15]
    plain_sql = str(mock_session.execute.call_args[0][0])
    bound_params = mock_session.execute.call_args[0][1]
    assert bound_params["query"] == "docker 预算 优化 方案"
    assert "participant_user_ids" not in plain_sql
    assert "end_time >=" not in plain_sql


@pytest.mark.asyncio
async def test_message_repository_bigm_lower_like_and_escaping():
    """验证 messages 关键词检索使用 lower(text) LIKE 命中 pg_bigm 索引，正确处理空白与通配符转义"""
    repo = MessageRepository()
    mock_session = AsyncMock()
    mock_session.execute.return_value = MagicMock(fetchall=MagicMock(return_value=[]))

    await repo.search_chat_history(
        session=mock_session,
        chat_id=-1001,
        start_time="2026-01-01T00:00:00+08:00",
        end_time="2026-12-31T23:59:59+08:00",
        keywords="  Docker\\100%_test  ",
    )

    stmt = mock_session.execute.call_args[0][0]
    compiled = stmt.compile()
    sql_lower = str(compiled).lower()
    assert "lower(messages.text) like" in sql_lower
    assert "ilike" not in sql_lower
    assert "%docker\\\\100\\%\\_test%" in compiled.params.values()

    # 纯空白关键词不生成 LIKE 过滤
    mock_session.execute.reset_mock()
    await repo.search_chat_history(
        session=mock_session,
        chat_id=-1001,
        start_time="2026-01-01T00:00:00+08:00",
        end_time="2026-12-31T23:59:59+08:00",
        keywords="   ",
    )
    blank_sql = str(mock_session.execute.call_args[0][0].compile()).lower()
    assert "like" not in blank_sql


@pytest.mark.asyncio
async def test_count_messages_or_events_bigm_escaping_and_blank_keywords():
    """验证 count_messages_or_events 走 lower(text) LIKE + 转义，且纯空白关键词安全返回 0"""
    repo = MessageRepository()
    mock_session = AsyncMock()

    # 1. 全为空白关键词时直接短路返回 0，避免误统计时间区间内全量消息
    empty_res = await repo.count_messages_or_events(
        session=mock_session,
        chat_id=-1001,
        start_time="2026-01-01T00:00:00+08:00",
        end_time="2026-12-31T23:59:59+08:00",
        keywords=["  ", ""],
    )
    assert empty_res["matching_count"] == 0
    assert empty_res["samples"] == []
    mock_session.execute.assert_not_called()

    # 2. 正常关键词走 lower(text) LIKE 且转义 \ / % / _
    mock_session.execute.side_effect = [
        MagicMock(scalar=MagicMock(return_value=1)),
        MagicMock(fetchall=MagicMock(return_value=[])),
    ]
    res = await repo.count_messages_or_events(
        session=mock_session,
        chat_id=-1001,
        start_time="2026-01-01T00:00:00+08:00",
        end_time="2026-12-31T23:59:59+08:00",
        keywords=[" 预算 ", "A\\B%C_D"],
    )
    assert res["matching_count"] == 1
    count_stmt = mock_session.execute.call_args_list[0][0][0].compile()
    assert "lower(messages.text) like" in str(count_stmt).lower()
    assert "%预算%" in count_stmt.params.values()
    assert "%a\\\\b\\%c\\_d%" in count_stmt.params.values()


@pytest.mark.asyncio
async def test_unchunked_queries_use_lateral_and_bounded_top_n():
    """验证 get_unchunked_chat_ids 走 JOIN LATERAL (LIMIT 1)，get_unchunked_stats 严格校验边界并走有界倒序探测。"""
    from sqlalchemy.dialects import postgresql

    repo = MessageRepository()
    mock_session = AsyncMock()
    cutoff = datetime(2026, 12, 1, tzinfo=UTC)
    mock_session.execute.return_value = MagicMock(
        fetchall=MagicMock(return_value=[(-1001,)]),
        fetchone=MagicMock(return_value=(30, datetime(2026, 12, 16, tzinfo=UTC))),
    )

    # 1. JOIN LATERAL (... LIMIT 1) + start_time 过滤
    chat_ids = await repo.get_unchunked_chat_ids(mock_session, start_time=cutoff)
    assert chat_ids == [-1001]
    ids_sql = str(
        mock_session.execute.call_args_list[0][0][0].compile(dialect=postgresql.dialect())
    ).lower()
    assert "from chats" in ids_sql
    assert "join lateral" in ids_sql
    assert "limit" in ids_sql
    assert "messages.created_at >=" in ids_sql
    assert "distinct" not in ids_sql

    # 2. 有界倒序探测（含显式 FROM (SELECT ...)、WHERE、返回值严格为 tuple）
    stats = await repo.get_unchunked_stats(
        mock_session, -1001, start_time=cutoff, max_count=30
    )
    assert type(stats) is tuple and stats == (30, datetime(2026, 12, 16, tzinfo=UTC))
    bounded_compiled = mock_session.execute.call_args_list[1][0][0].compile(
        dialect=postgresql.dialect()
    )
    bounded_sql = str(bounded_compiled).lower()
    assert "from (select messages.created_at" in bounded_sql
    assert "messages.chat_id =" in bounded_sql
    assert "messages.chunked is false" in bounded_sql
    assert "messages.created_at >=" in bounded_sql
    assert "order by messages.created_at desc" in bounded_sql
    assert "limit" in bounded_sql
    assert 30 in bounded_compiled.params.values()

    # 3. 无界 branches 使用 count(*) 且无 LIMIT（不因 Message.id 阻断 Index Only Scan）
    await repo.get_unchunked_stats(mock_session, -1001)
    exact_sql = str(
        mock_session.execute.call_args_list[2][0][0].compile(dialect=postgresql.dialect())
    ).lower()
    assert "count(*)" in exact_sql
    assert "limit" not in exact_sql

    # 4. 边界：max_count=0 短路不查库；max_count<0 抛出 ValueError；fetchone() 为 None 安全回退
    mock_session.execute.reset_mock()
    assert await repo.get_unchunked_stats(mock_session, -1001, max_count=0) == (0, None)
    mock_session.execute.assert_not_called()

    with pytest.raises(ValueError, match="max_count"):
        await repo.get_unchunked_stats(mock_session, -1001, max_count=-1)

    mock_session.execute.return_value = MagicMock(fetchone=MagicMock(return_value=None))
    assert await repo.get_unchunked_stats(mock_session, -1001, max_count=5) == (0, None)
