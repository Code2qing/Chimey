from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.workers.chunker_worker import ChunkerWorker
from tests.conftest import FakeSessionFactory


@pytest.mark.asyncio
async def test_chunker_capacity_trigger():
    chat_id = -100123

    # 模拟返回未切片消息数量为 25 条（触发容量上限）
    mock_session = AsyncMock()
    mock_session.add = MagicMock()
    mock_session.execute = AsyncMock()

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
    # 3. chat timezone lookup
    # 4. execute update messages chunked=True (inside begin())
    chat_result = MagicMock(scalar_one_or_none=MagicMock(return_value=None))
    update_result = MagicMock()
    mock_session.execute.side_effect = [count_result, messages_result, chat_result, update_result]

    session_factory = FakeSessionFactory(mock_session)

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
    # 验证只读查询与原子写事务分离并自动提交
    assert session_factory.read_count == 1
    assert session_factory.begin_count == 1
    assert session_factory.commit_count == 1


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

    session_factory = FakeSessionFactory(mock_session)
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
    # 验证写入的 DialogueChunk.search_text 与 raw_content 单条截断一致且不含元数据/截断后缀噪声
    added_chunk = mock_session.add.call_args[0][0]
    assert added_chunk.search_text
    assert "已截断" not in added_chunk.search_text
    assert "message_id" not in added_chunk.search_text
    assert "a" * 500 in added_chunk.search_text
    assert "a" * 501 not in added_chunk.search_text


@pytest.mark.asyncio
async def test_chunker_global_single_message_max_length_override():
    """验证全局配置 chunker_single_message_max_length 同步控制 raw_content 与 search_text 单条截断"""
    from src.services.global_config import global_config_store

    chat_id = -100999
    mock_session = AsyncMock()
    mock_session.add = MagicMock()
    mock_session.execute = AsyncMock()
    mock_session.commit = AsyncMock()

    long_msg_text = "预算表" + ("测试" * 40) + "超限尾部经费"
    messages = [
        MagicMock(
            id=i,
            chat_id=chat_id,
            message_id=i,
            user_id=1,
            full_name="Alice",
            username="alice",
            text=long_msg_text if i == 1 else "短消息",
            created_at=datetime(2026, 9, 18, 10, i, 0, tzinfo=UTC),
            chunked=False,
            reply_to_message_id=None,
        )
        for i in range(1, 26)
    ]

    count_result = MagicMock()
    count_result.fetchone.return_value = (25, messages[-1].created_at)
    messages_result = MagicMock()
    messages_result.scalars.return_value.all.return_value = messages
    chat_result = MagicMock(scalar_one_or_none=MagicMock(return_value=None))
    mock_session.execute.side_effect = [count_result, messages_result, chat_result, MagicMock()]

    mock_embedding = AsyncMock()
    mock_embedding.get_embedding = AsyncMock(return_value=[0.1] * 1024)
    worker = ChunkerWorker(
        session_factory=FakeSessionFactory(mock_session),
        embedding_service=mock_embedding,
    )

    global_config_store.override_for_test(chunker_single_message_max_length=60)
    try:
        created = await worker.process_chat_chunks(chat_id)
    finally:
        global_config_store.reset_cache()

    assert created == 1
    added_chunk = mock_session.add.call_args[0][0]
    assert "...[已截断]" in added_chunk.raw_content
    assert "超限尾部经费" not in added_chunk.raw_content
    assert "预算" in added_chunk.search_text
    assert "经费" not in added_chunk.search_text


@pytest.mark.asyncio
async def test_chunker_message_id_and_reply_to_in_raw_content():
    """测试分块 raw_content 规范化格式：注入 [message_id: ...] 与 [reply_to: ...]"""
    chat_id = -100123

    mock_session = AsyncMock()
    mock_session.add = MagicMock()
    mock_session.execute = AsyncMock()
    mock_session.commit = AsyncMock()

    m1 = MagicMock(
        id=1,
        chat_id=chat_id,
        message_id=5001,
        full_name="Alice",
        username="alice",
        text="今天吃什么？",
        created_at=datetime(2026, 9, 18, 10, 0, 0, tzinfo=UTC),
        chunked=False,
        reply_to_message_id=None,
    )
    m2 = MagicMock(
        id=2,
        chat_id=chat_id,
        message_id=5002,
        full_name="Bob",
        username="bob",
        text="吃火锅吧！",
        created_at=datetime(2026, 9, 18, 10, 1, 0, tzinfo=UTC),
        chunked=False,
        reply_to_message_id=5001,
    )
    messages = [m1, m2] + [
        MagicMock(
            id=i + 3,
            chat_id=chat_id,
            message_id=5003 + i,
            full_name=f"User_{i}",
            username=f"user_{i}",
            text="聊天文本",
            created_at=datetime(2026, 9, 18, 10, 2 + i, 0, tzinfo=UTC),
            chunked=False,
            reply_to_message_id=None,
        )
        for i in range(23)
    ]

    count_result = MagicMock()
    count_result.fetchone.return_value = (25, messages[-1].created_at)

    messages_result = MagicMock()
    messages_result.scalars.return_value.all.return_value = messages

    chat_result = MagicMock(scalar_one_or_none=MagicMock(return_value=None))
    mock_session.execute.side_effect = [count_result, messages_result, chat_result, MagicMock()]

    session_factory = FakeSessionFactory(mock_session)
    mock_embedding = AsyncMock()
    mock_embedding.get_embedding = AsyncMock(return_value=[0.1] * 1024)

    worker = ChunkerWorker(
        session_factory=session_factory,
        embedding_service=mock_embedding,
    )

    created = await worker.process_chat_chunks(chat_id)
    assert created == 1

    embedded_content = mock_embedding.get_embedding.call_args[0][0]
    # 验证 m1 包含 [message_id: 5001]，无 reply_to
    assert "[message_id: 5001] [2026-09-18 18:00:00] Alice: 今天吃什么？" in embedded_content
    # 验证 m2 包含 [message_id: 5002] [reply_to: 5001]
    assert "[message_id: 5002] [reply_to: 5001] [2026-09-18 18:01:00] Bob: 吃火锅吧！" in embedded_content


@pytest.mark.asyncio
async def test_chunker_recent_days_filter():
    """测试指定 recent_days 时，过滤掉超出时间窗口的历史未分块消息"""
    chat_id = -100123

    mock_session = AsyncMock()
    mock_msg_repo = AsyncMock()
    mock_chunk_repo = AsyncMock()
    mock_chat_repo = AsyncMock()
    mock_chat_repo.get_chat.return_value = MagicMock(timezone="Asia/Shanghai")

    session_factory = FakeSessionFactory(mock_session)
    mock_embedding = AsyncMock()
    mock_embedding.get_embedding.return_value = [0.1] * 1024

    # 1. 模拟统计：在最近 7 天内有 25 条消息
    latest_time = datetime.now(UTC)
    mock_msg_repo.get_unchunked_stats.return_value = (25, latest_time)
    mock_msg_repo.get_unchunked_chat_ids.return_value = [chat_id]

    messages = [
        MagicMock(
            id=i,
            chat_id=chat_id,
            message_id=i + 100,
            user_id=1,
            full_name="User",
            username="user",
            text="Msg",
            created_at=latest_time,
            chunked=False,
            reply_to_message_id=None,
        )
        for i in range(25)
    ]
    mock_msg_repo.get_unchunked_batch.return_value = messages

    worker = ChunkerWorker(
        session_factory=session_factory,
        embedding_service=mock_embedding,
        message_repo=mock_msg_repo,
        chunk_repo=mock_chunk_repo,
        chat_repo=mock_chat_repo,
        recent_days=7,
    )

    created = await worker.run_once()
    assert created == 1

    # 验证 get_unchunked_chat_ids 传了 start_time
    assert mock_msg_repo.get_unchunked_chat_ids.call_count == 1
    call_start_time = mock_msg_repo.get_unchunked_chat_ids.call_args.kwargs["start_time"]
    assert call_start_time is not None
    # 验证 start_time 大约在 7 天前
    time_diff = (datetime.now(UTC) - call_start_time).total_seconds()
    assert 6.9 * 86400 <= time_diff <= 7.1 * 86400

    # 验证 get_unchunked_stats 也携带了 start_time
    mock_msg_repo.get_unchunked_stats.assert_called_once()
    assert mock_msg_repo.get_unchunked_stats.call_args.kwargs["start_time"] is not None

    # 验证 get_unchunked_batch 也携带了 start_time
    mock_msg_repo.get_unchunked_batch.assert_called_once()
    assert mock_msg_repo.get_unchunked_batch.call_args.kwargs["start_time"] is not None


