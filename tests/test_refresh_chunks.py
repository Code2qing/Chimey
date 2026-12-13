from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from scripts.refresh_chunks_raw_content import (
    format_chunk_messages,
    get_chat_timezone,
    refresh_chunks,
)
from src.db.models import Message


def test_format_chunk_messages():
    """测试 format_chunk_messages 规范化输出"""
    t1 = datetime(2026, 9, 18, 10, 0, 0, tzinfo=UTC)
    t2 = datetime(2026, 9, 18, 10, 1, 0, tzinfo=UTC)

    m1 = Message(
        id=1,
        chat_id=-100123,
        message_id=8001,
        full_name="Alice",
        username="alice",
        text="今天去哪聚餐？",
        created_at=t1,
        reply_to_message_id=None,
    )
    m2 = Message(
        id=2,
        chat_id=-100123,
        message_id=8002,
        full_name="Bob",
        username="bob",
        text="海鲜大排档！",
        created_at=t2,
        reply_to_message_id=8001,
    )

    formatted = format_chunk_messages([m1, m2], timezone_str="Asia/Shanghai")
    lines = formatted.splitlines()

    assert len(lines) == 2
    assert lines[0] == "[message_id: 8001] [2026-09-18 18:00:00] Alice: 今天去哪聚餐？"
    assert lines[1] == "[message_id: 8002] [reply_to: 8001] [2026-09-18 18:01:00] Bob: 海鲜大排档！"


def test_format_chunk_messages_truncation():
    """测试单条超长消息截断至 500 字符"""
    t = datetime(2026, 9, 18, 10, 0, 0, tzinfo=UTC)
    long_msg = Message(
        id=1,
        chat_id=-100123,
        message_id=9001,
        full_name="Alice",
        username="alice",
        text="X" * 600,
        created_at=t,
        reply_to_message_id=None,
    )

    formatted = format_chunk_messages([long_msg])
    assert "...[已截断]" in formatted
    assert "X" * 500 in formatted
    assert "X" * 501 not in formatted


@pytest.mark.asyncio
async def test_get_chat_timezone_caching():
    """测试群组时区查询与本地字典缓存"""
    mock_session = AsyncMock()
    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = "America/New_York"
    mock_session.execute.return_value = mock_result

    cache: dict[int, str] = {}
    tz = await get_chat_timezone(mock_session, -100999, cache)
    assert tz == "America/New_York"
    assert cache[-100999] == "America/New_York"
    assert mock_session.execute.call_count == 1

    # 第二次命中缓存，不再执行数据库查询
    tz2 = await get_chat_timezone(mock_session, -100999, cache)
    assert tz2 == "America/New_York"
    assert mock_session.execute.call_count == 1


@pytest.mark.asyncio
async def test_refresh_chunks_lifecycle():
    """测试完整的分块刷新生命周期：跳过已升级、更新未升级"""
    mock_session = AsyncMock()

    # 1. 模拟总数统计返回 2
    count_res = MagicMock()
    count_res.scalar.return_value = 2

    # 2. 模拟拉取 chunks：chunk1 为旧格式，chunk2 为已升级格式
    chunk1 = MagicMock(
        id=101,
        chat_id=-100111,
        start_message_id=1,
        end_message_id=2,
        raw_content="[2026-09-18 10:00:00] Alice: 旧格式文本",
    )
    chunk2 = MagicMock(
        id=102,
        chat_id=-100111,
        start_message_id=3,
        end_message_id=4,
        raw_content="[message_id: 3] [2026-09-18 10:01:00] Bob: 新格式文本",
    )

    chunks_res = MagicMock()
    chunks_res.scalars.return_value.all.return_value = [chunk1, chunk2]

    # chunk1 对应的原始消息
    msg1 = Message(
        id=1,
        chat_id=-100111,
        message_id=1,
        full_name="Alice",
        username="alice",
        text="旧格式文本",
        created_at=datetime(2026, 9, 18, 10, 0, 0, tzinfo=UTC),
        reply_to_message_id=None,
    )
    msgs_res = MagicMock()
    msgs_res.scalars.return_value.all.return_value = [msg1]

    # 时区查询
    tz_res = MagicMock()
    tz_res.scalar_one_or_none.return_value = "Asia/Shanghai"

    # 第二批次拉取为空，结束循环
    empty_chunks_res = MagicMock()
    empty_chunks_res.scalars.return_value.all.return_value = []

    mock_session.execute.side_effect = [
        count_res,          # count chunks
        chunks_res,         # fetch batch 1
        msgs_res,           # fetch messages for chunk1
        tz_res,             # get timezone for chat
        empty_chunks_res,   # fetch batch 2 (empty)
    ]

    class SessionContext:
        async def __aenter__(self):
            return mock_session

        async def __aexit__(self, exc_type, exc_val, exc_tb):
            pass

    with patch("scripts.refresh_chunks_raw_content.async_session_factory", return_value=SessionContext()):
        stats = await refresh_chunks(chat_id=-100111, dry_run=False, force=False)

        assert stats["total_scanned"] == 2
        assert stats["updated"] == 1
        assert stats["skipped"] == 1
        # chunk1 成功被更新为包含 [message_id: 1] 的新格式，且同步刷新了 search_text
        assert chunk1.raw_content.startswith("[message_id: 1]")
        assert chunk1.search_text
        assert "message_id" not in chunk1.search_text
        # 验证调用了 commit
        mock_session.commit.assert_called_once()
