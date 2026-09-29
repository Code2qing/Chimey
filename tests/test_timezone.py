from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.db.models import Chat, Message
from src.db.repositories.message import MessageRepository
from src.utils.timezone import (
    format_datetime_for_chat,
    parse_iso_with_chat_timezone,
)
from src.workers.chunker_worker import ChunkerWorker


def test_parse_iso_with_chat_timezone_naive_timestamp():
    """测试当 LLM 偷懒漏传时区偏移时（如 2026-09-17T00:00:00），
    系统能自动将其绑定为 Asia/Shanghai (+08:00)，避免被当成 UTC 导致 8 小时查询区间严重平移。
    """
    naive_str = "2026-09-17T00:00:00"
    # Asia/Shanghai 零点对应 UTC 前一天 16:00
    parsed_utc = parse_iso_with_chat_timezone(naive_str, "Asia/Shanghai")
    assert parsed_utc.tzinfo == UTC
    assert parsed_utc.year == 2026
    assert parsed_utc.month == 9
    assert parsed_utc.day == 16
    assert parsed_utc.hour == 16
    assert parsed_utc.minute == 0


def test_parse_iso_with_chat_timezone_explicit_offset():
    """测试若 LLM 显式传了时区偏移，直接依据其真实偏移换算为 UTC"""
    explicit_str = "2026-09-17T00:00:00+08:00"
    parsed_utc = parse_iso_with_chat_timezone(explicit_str, "UTC")
    assert parsed_utc.tzinfo == UTC
    assert parsed_utc.day == 16
    assert parsed_utc.hour == 16


def test_format_datetime_for_chat():
    """测试将数据库中存储的 UTC 时间正确本地化转换为群员所在时区"""
    utc_dt = datetime(2026, 9, 18, 12, 30, 0, tzinfo=UTC)

    # 1. 转换为北京时间 (+8h) -> 20:30:00
    shanghai_time = format_datetime_for_chat(utc_dt, "Asia/Shanghai")
    assert shanghai_time == "2026-09-18 20:30:00"

    # 2. 转换为纽约时间 (EDT -4h) -> 08:30:00
    ny_time = format_datetime_for_chat(utc_dt, "America/New_York")
    assert ny_time == "2026-09-18 08:30:00"


@pytest.mark.asyncio
async def test_message_repo_search_localized_output():
    """测试 MessageRepository 查询结果的时间输出已经过本地化时区转换"""
    repo = MessageRepository()
    mock_session = AsyncMock()

    # 数据库存储的是 UTC 12:00:00（群员北京时间 20:00 说的“吃晚饭”）
    db_created_at = datetime(2026, 9, 18, 12, 0, 0, tzinfo=UTC)
    mock_row = MagicMock(
        full_name="张三",
        username="zhangsan",
        text="刚吃饱晚饭",
        created_at=db_created_at,
    )
    mock_session.execute.return_value = MagicMock(fetchall=MagicMock(return_value=[mock_row]))

    results, has_more = await repo.search_chat_history(
        session=mock_session,
        chat_id=123,
        start_time="2026-09-18T00:00:00",  # naive 字符串
        end_time="2026-09-18T23:59:59",
        timezone_str="Asia/Shanghai",
    )

    assert len(results) == 1
    assert has_more is False
    # 吐给 LLM 的时间必须是本地北京时间 20:00:00，绝不能是 UTC 12:00:00
    assert results[0]["time"] == "2026-09-18 20:00:00"


@pytest.mark.asyncio
async def test_chunker_worker_localizes_raw_content():
    """测试 ChunkerWorker 打包 raw_content 时依据群设置的时区转换时间戳"""
    chat_id = -100888
    mock_session = AsyncMock()
    mock_session.commit = AsyncMock()

    # 模拟群时区为 Asia/Shanghai
    mock_chat = Chat(chat_id=chat_id, title="Shanghai Group", timezone="Asia/Shanghai")
    mock_chat_repo = AsyncMock()
    mock_chat_repo.get_chat.return_value = mock_chat

    # 构造一条 UTC 12:00 发送的消息
    m1 = Message(
        id=1,
        chat_id=chat_id,
        message_id=10,
        user_id=101,
        full_name="Alice",
        text="吃完晚饭去跑步",
        created_at=datetime(2026, 9, 18, 12, 0, 0, tzinfo=UTC),
        chunked=False,
    )
    messages = [m1] * 25  # 25条触发容量上限

    mock_msg_repo = AsyncMock()
    mock_msg_repo.get_unchunked_stats.return_value = (25, messages[-1].created_at)
    mock_msg_repo.get_unchunked_batch.return_value = messages

    mock_chunk_repo = AsyncMock()
    mock_embedding = AsyncMock()
    mock_embedding.get_embedding.return_value = [0.1] * 1024

    class SessionContext:
        async def __aenter__(self):
            return mock_session

        async def __aexit__(self, exc_type, exc_val, exc_tb):
            pass

    session_factory = MagicMock(return_value=SessionContext())

    worker = ChunkerWorker(
        session_factory=session_factory,
        embedding_service=mock_embedding,
        chat_repo=mock_chat_repo,
        message_repo=mock_msg_repo,
        chunk_repo=mock_chunk_repo,
    )

    await worker.process_chat_chunks(chat_id)

    mock_chunk_repo.create_chunk.assert_called_once()
    raw_content = mock_chunk_repo.create_chunk.call_args.kwargs["raw_content"]
    # 验证 raw_content 中格式化出来的必须是群本地时间 20:00:00，绝非 UTC 12:00:00
    assert "[2026-09-18 20:00:00]" in raw_content
