from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.db.models import User
from src.services.tools import (
    dispatch_tool_call,
    exec_count_messages_or_events,
    exec_search_chat_history,
)
from tests.conftest import FakeSessionFactory


@pytest.mark.asyncio
async def test_search_chat_history_pagination_ordering_timezone_and_zero_limit():
    """验证 search_chat_history 的正/倒序游标分页、时区本地化输出以及 limit=0 透传。"""
    mock_session = AsyncMock()
    rows = [
        MagicMock(message_id=101, full_name="Alice", username="alice", text="msg 101", created_at=datetime(2026, 9, 18, 12, 0, tzinfo=UTC), reply_to_message_id=None),
        MagicMock(message_id=102, full_name="Bob", username="bob", text="msg 102", created_at=datetime(2026, 9, 18, 12, 1, tzinfo=UTC), reply_to_message_id=None),
        MagicMock(message_id=103, full_name="Charlie", username="charlie", text="msg 103", created_at=datetime(2026, 9, 18, 12, 2, tzinfo=UTC), reply_to_message_id=None),
    ]

    # 1. order="asc" + has_more=True + UTC 12:00 转为 Asia/Shanghai 20:00:00
    mock_session.execute.return_value = MagicMock(fetchall=MagicMock(return_value=rows))
    res_asc = await exec_search_chat_history(
        session=mock_session,
        chat_id=123,
        start_time="2026-09-18T00:00:00",
        end_time="2026-09-18T23:59:59",
        limit=2,
        order="asc",
        timezone_str="Asia/Shanghai",
    )
    assert res_asc["has_more"] is True
    assert [m["message_id"] for m in res_asc["messages"]] == [101, 102]
    assert res_asc["messages"][0]["time"] == "2026-09-18 20:00:00"
    assert res_asc["next_after_message_id"] == 102
    assert "next_before_message_id" not in res_asc

    # 2. order="desc" + has_more=True + SQL 包含 DESC
    mock_session.execute.return_value = MagicMock(fetchall=MagicMock(return_value=list(reversed(rows))))
    res_desc = await exec_search_chat_history(
        session=mock_session,
        chat_id=123,
        start_time="2026-09-18T00:00:00+08:00",
        end_time="2026-09-18T23:59:59+08:00",
        limit=2,
        order="desc",
    )
    assert res_desc["has_more"] is True
    assert [m["message_id"] for m in res_desc["messages"]] == [103, 102]
    assert res_desc["next_before_message_id"] == 102
    assert "next_after_message_id" not in res_desc
    assert "DESC" in str(mock_session.execute.call_args[0][0])

    # 3. dispatch_tool_call 透传游标参数与显式 limit=0（不被 falsy or 覆写）
    mock_msg_repo = AsyncMock()
    mock_msg_repo.search_chat_history.return_value = ([], False)
    await dispatch_tool_call(
        session_factory=FakeSessionFactory(mock_session),
        chat_id=123,
        func_name="search_chat_history",
        args={
            "start_time": "2026-09-18T00:00:00+08:00",
            "end_time": "2026-09-18T23:59:59+08:00",
            "after_message_id": 102,
            "before_message_id": 200,
            "limit": 0,
        },
        message_repo=mock_msg_repo,
        user_repo=AsyncMock(),
    )
    call_kwargs = mock_msg_repo.search_chat_history.call_args.kwargs
    assert call_kwargs["after_message_id"] == 102
    assert call_kwargs["before_message_id"] == 200
    assert call_kwargs["limit"] == 0


@pytest.mark.asyncio
async def test_count_messages_or_events_execution():
    mock_session = AsyncMock()
    count_res = MagicMock(scalar=MagicMock(return_value=3))
    samples = [
        MagicMock(full_name="Alice", username="alice", text=t, created_at=datetime(2026, 9, 18, h, 0))
        for t, h in [("我在吃拉面", 12), ("晚上吃火锅", 18), ("好饿想吃饭", 22)]
    ]
    alice_user = User(
        user_id=101,
        current_full_name="Alice",
        current_username="alice",
        historical_names=["Alice"],
        historical_usernames=["alice"],
    )
    mock_session.execute.side_effect = [
        MagicMock(scalars=MagicMock(return_value=MagicMock(all=MagicMock(return_value=[alice_user])))),
        count_res,
        MagicMock(fetchall=MagicMock(return_value=samples)),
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
    """安全测试：即使模型参数尝试伪造跨群 chat_id，dispatch_tool_call 也强制以真实 chat_id 为准。"""
    mock_session = AsyncMock()
    mock_session.execute.return_value = MagicMock(fetchall=MagicMock(return_value=[]))

    # 1. 仓储注入校验：伪造 chat_id 被剥离，仓储只收到真实 chat_id=123
    mock_msg_repo = AsyncMock()
    mock_msg_repo.search_chat_history.return_value = ([], False)
    evil_args = {
        "chat_id": 999999,
        "start_time": "2026-09-18T00:00:00+08:00",
        "end_time": "2026-09-18T23:59:59+08:00",
    }
    await dispatch_tool_call(
        session_factory=FakeSessionFactory(mock_session),
        chat_id=123,
        func_name="search_chat_history",
        args=evil_args,
        message_repo=mock_msg_repo,
        user_repo=AsyncMock(),
    )
    assert "chat_id" not in evil_args
    assert mock_msg_repo.search_chat_history.call_args.kwargs["chat_id"] == 123

    # 2. 真实 SQL 编译参数校验：绑定参数含 123 且绝不含 999999
    evil_args2 = {
        "chat_id": 999999,
        "start_time": "2026-09-18T00:00:00+08:00",
        "end_time": "2026-09-18T23:59:59+08:00",
    }
    await dispatch_tool_call(
        session_factory=FakeSessionFactory(mock_session),
        chat_id=123,
        func_name="search_chat_history",
        args=evil_args2,
    )
    compiled_params = mock_session.execute.call_args[0][0].compile().params
    assert 123 in compiled_params.values()
    assert 999999 not in compiled_params.values()
