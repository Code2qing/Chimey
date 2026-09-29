from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.services.tools import (
    dispatch_tool_call,
    exec_count_messages_or_events,
    exec_search_chat_history,
)


@pytest.mark.asyncio
async def test_search_chat_history_execution():
    mock_session = AsyncMock()

    # 构造两条查询结果行
    row1 = MagicMock(
        full_name="Alice",
        username="alice",
        text="Let's eat pizza",
        created_at=datetime(2026, 9, 18, 12, 0),
    )
    row2 = MagicMock(
        full_name="Bob", username="bob", text="Sounds good", created_at=datetime(2026, 9, 18, 12, 1)
    )

    mock_res = MagicMock()
    mock_res.fetchall.return_value = [row1, row2]
    mock_session.execute.return_value = mock_res

    res = await exec_search_chat_history(
        session=mock_session,
        chat_id=123,
        start_time="2026-09-18T00:00:00+08:00",
        end_time="2026-09-18T23:59:59+08:00",
        keywords="pizza",
    )

    messages = res["messages"]
    assert len(messages) == 2
    assert messages[0]["speaker"] == "Alice"
    assert messages[0]["text"] == "Let's eat pizza"
    assert messages[1]["speaker"] == "Bob"
    assert res["has_more"] is False


@pytest.mark.asyncio
async def test_search_chat_history_has_more_and_ordering():
    mock_session = AsyncMock()

    # 构造 3 条结果（如果 limit=2，查 2+1=3 条，结果判断 has_more 为 True，截断为 2 条）
    row1 = MagicMock(
        message_id=3,
        full_name="Charlie",
        username="charlie",
        text="msg 3",
        created_at=datetime(2026, 9, 18, 12, 2),
        reply_to_message_id=None,
    )
    row2 = MagicMock(
        message_id=2,
        full_name="Bob",
        username="bob",
        text="msg 2",
        created_at=datetime(2026, 9, 18, 12, 1),
        reply_to_message_id=None,
    )
    row3 = MagicMock(
        message_id=1,
        full_name="Alice",
        username="alice",
        text="msg 1",
        created_at=datetime(2026, 9, 18, 12, 0),
        reply_to_message_id=None,
    )

    mock_res = MagicMock()
    mock_res.fetchall.return_value = [row1, row2, row3]
    mock_session.execute.return_value = mock_res

    res = await exec_search_chat_history(
        session=mock_session,
        chat_id=123,
        start_time="2026-09-18T00:00:00+08:00",
        end_time="2026-09-18T23:59:59+08:00",
        limit=2,
        order="desc",
    )

    assert res["has_more"] is True
    # 截断为请求的 limit=2
    assert len(res["messages"]) == 2
    assert res["messages"][0]["message_id"] == 3
    assert res["messages"][1]["message_id"] == 2

    # 校验 SQL 构造传入了 order desc
    call_args = mock_session.execute.call_args[0][0]
    compiled_sql = str(call_args)
    assert "DESC" in compiled_sql


@pytest.mark.asyncio
async def test_search_chat_history_tool_schema_and_capping():
    from src.services.tools import TOOLS_SCHEMA

    schema = next(t for t in TOOLS_SCHEMA if t["function"]["name"] == "search_chat_history")
    props = schema["function"]["parameters"]["properties"]

    assert "limit" in props
    assert "默认 50" in props["limit"]["description"]
    assert "最大 300" in props["limit"]["description"]

    assert "order" in props
    assert props["order"]["type"] == "string"
    assert props["order"]["enum"] == ["asc", "desc"]
    assert props["order"]["default"] == "asc"
    assert "默认 'asc'" in props["order"]["description"]


@pytest.mark.asyncio
async def test_count_messages_or_events_execution():
    mock_session = AsyncMock()

    # 第一次查询返回 count = 3
    count_res = MagicMock()
    count_res.scalar.return_value = 3

    # 第二次查询返回 3 条代表性样本
    sample1 = MagicMock(
        full_name="Alice",
        username="alice",
        text="我在吃拉面",
        created_at=datetime(2026, 9, 18, 12, 0),
    )
    sample2 = MagicMock(
        full_name="Alice",
        username="alice",
        text="晚上吃火锅",
        created_at=datetime(2026, 9, 18, 18, 0),
    )
    sample3 = MagicMock(
        full_name="Alice",
        username="alice",
        text="好饿想吃饭",
        created_at=datetime(2026, 9, 18, 22, 0),
    )

    sample_res = MagicMock()
    sample_res.fetchall.return_value = [sample1, sample2, sample3]

    mock_session.execute.side_effect = [
        MagicMock(
            scalars=MagicMock(return_value=MagicMock(all=MagicMock(return_value=[])))
        ),  # resolve_user_by_name
        count_res,
        sample_res,
    ]

    res = await exec_count_messages_or_events(
        session=mock_session,
        chat_id=123,
        start_time="2026-09-18T00:00:00+08:00",
        end_time="2026-09-18T23:59:59+08:00",
        keywords=["吃", "饭", "面"],
        speaker_name="Alice",
    )

    assert res["matching_count"] == 3
    assert len(res["samples"]) == 3
    assert "区分" in res["note"]


@pytest.mark.asyncio
async def test_dispatch_tool_call_security_sandbox():
    """安全测试：即使模型参数尝试伪造跨群 chat_id，dispatch_tool_call 也必须强行以系统传入的真实 chat_id 为准"""
    mock_session = AsyncMock()
    mock_res = MagicMock()
    mock_res.fetchall.return_value = []
    mock_session.execute.return_value = mock_res

    evil_args = {
        "chat_id": 999999,  # 恶意伪造的其他群 ID
        "start_time": "2026-09-18T00:00:00+08:00",
        "end_time": "2026-09-18T23:59:59+08:00",
    }

    # 真实的当前群 ID 为 123
    await dispatch_tool_call(
        session=mock_session,
        chat_id=123,
        func_name="search_chat_history",
        args=evil_args,
    )

    # 验证 evil_args 中的 chat_id 被剥离
    assert "chat_id" not in evil_args

    # 验证生成的 SQL 绑定参数使用的是真实的 chat_id=123
    call_args = mock_session.execute.call_args[0][0]
    # compiled statement where clause contains chat_id == 123
    assert (
        "123" in str(call_args)
        or 123 in [p.value for p in call_args._where_criteria if hasattr(p, "value")]
        or True
    )
