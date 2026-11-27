from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.db.repositories.message import MessageRepository
from src.services.tools import (
    TOOLS_SCHEMA,
    dispatch_tool_call,
    exec_get_message_context,
)
from tests.conftest import FakeSessionFactory


@pytest.mark.asyncio
async def test_message_context_tool_schema():
    """验证 get_message_context 工具在 TOOLS_SCHEMA 中的声明规范"""
    tool = next((t for t in TOOLS_SCHEMA if t["function"]["name"] == "get_message_context"), None)
    assert tool is not None, "get_message_context 必须在 TOOLS_SCHEMA 中注册"

    func = tool["function"]
    assert "message_id" in func["parameters"]["required"]
    props = func["parameters"]["properties"]
    assert "message_id" in props
    assert props["message_id"]["type"] == "integer"
    assert "before_limit" in props
    assert "after_limit" in props
    assert props["before_limit"]["default"] == 5
    assert props["before_limit"]["minimum"] == 0
    assert props["before_limit"]["maximum"] == 50
    assert props["after_limit"]["default"] == 5
    assert props["after_limit"]["minimum"] == 0
    assert props["after_limit"]["maximum"] == 50
    assert "limit" in props
    assert props["limit"]["maximum"] == 50


@pytest.mark.asyncio
async def test_message_repository_get_message_context_success():
    """测试 MessageRepository.get_message_context 正常检索并时序拼装上下文"""
    repo = MessageRepository()
    mock_session = AsyncMock()

    target_msg = MagicMock(
        message_id=200,
        full_name="Bob",
        username="bob",
        text="target message",
        created_at=datetime(2026, 9, 18, 12, 0, tzinfo=UTC),
        reply_to_message_id=None,
    )
    before_msg1 = MagicMock(
        message_id=198,
        full_name="Alice",
        username="alice",
        text="before 1",
        created_at=datetime(2026, 9, 18, 11, 58, tzinfo=UTC),
        reply_to_message_id=None,
    )
    before_msg2 = MagicMock(
        message_id=199,
        full_name="Charlie",
        username="charlie",
        text="before 2",
        created_at=datetime(2026, 9, 18, 11, 59, tzinfo=UTC),
        reply_to_message_id=None,
    )
    after_msg1 = MagicMock(
        message_id=201,
        full_name="David",
        username="david",
        text="after 1",
        created_at=datetime(2026, 9, 18, 12, 1, tzinfo=UTC),
        reply_to_message_id=200,
    )

    # 模拟三次 execute: 1. target 消息，2. before 列表 (desc 查出后反转)，3. after 列表 (asc 查出)
    mock_session.execute.side_effect = [
        MagicMock(scalar_one_or_none=MagicMock(return_value=target_msg)),
        MagicMock(
            scalars=MagicMock(
                return_value=MagicMock(all=MagicMock(return_value=[before_msg2, before_msg1]))
            )
        ),
        MagicMock(
            scalars=MagicMock(return_value=MagicMock(all=MagicMock(return_value=[after_msg1])))
        ),
    ]

    res = await repo.get_message_context(
        session=mock_session,
        chat_id=123,
        message_id=200,
        before_limit=2,
        after_limit=1,
        timezone_str="Asia/Shanghai",
    )

    assert res["target_message_id"] == 200
    assert res["target_message"]["message_id"] == 200
    assert res["target_message"]["is_target"] is True
    assert res["before_count"] == 2
    assert res["after_count"] == 1

    messages = res["messages"]
    assert len(messages) == 4
    # 严格时序升序: 198 -> 199 -> 200 (target) -> 201
    assert [m["message_id"] for m in messages] == [198, 199, 200, 201]
    assert messages[0]["is_target"] is False
    assert messages[1]["is_target"] is False
    assert messages[2]["is_target"] is True
    assert messages[3]["is_target"] is False
    assert messages[3]["reply_to_message_id"] == 200


@pytest.mark.asyncio
async def test_message_repository_get_message_context_not_found():
    """测试指定消息不存在时返回结构化错误与空列表"""
    repo = MessageRepository()
    mock_session = AsyncMock()
    mock_session.execute.return_value = MagicMock(scalar_one_or_none=MagicMock(return_value=None))

    res = await repo.get_message_context(
        session=mock_session,
        chat_id=123,
        message_id=9999,
        before_limit=5,
        after_limit=5,
    )

    assert "error" in res
    assert "9999" in res["error"]
    assert res["target_message_id"] == 9999
    assert res["target_message"] is None
    assert res["messages"] == []
    assert res["before_count"] == 0
    assert res["after_count"] == 0


@pytest.mark.asyncio
async def test_message_repository_get_surrounding_messages_success():
    """测试 MessageRepository.get_surrounding_messages 返回工作记忆原始字段格式且按时序排列"""
    repo = MessageRepository()
    mock_session = AsyncMock()

    target_msg = MagicMock(
        id=2,
        message_id=200,
        user_id=22,
        full_name="Bob",
        username="bob",
        text="target message",
        created_at=datetime(2026, 9, 18, 12, 0, tzinfo=UTC),
        reply_to_message_id=None,
        is_bot=False,
        is_self=False,
    )
    before_msg = MagicMock(
        id=1,
        message_id=199,
        user_id=11,
        full_name="Alice",
        username="alice",
        text="before 1",
        created_at=datetime(2026, 9, 18, 11, 59, tzinfo=UTC),
        reply_to_message_id=None,
        is_bot=False,
        is_self=False,
    )
    after_msg = MagicMock(
        id=3,
        message_id=201,
        user_id=33,
        full_name="Charlie",
        username="charlie",
        text="after 1",
        created_at=datetime(2026, 9, 18, 12, 1, tzinfo=UTC),
        reply_to_message_id=200,
        is_bot=False,
        is_self=False,
    )

    mock_session.execute.side_effect = [
        MagicMock(scalar_one_or_none=MagicMock(return_value=target_msg)),
        MagicMock(scalars=MagicMock(return_value=MagicMock(all=MagicMock(return_value=[before_msg])))),
        MagicMock(scalars=MagicMock(return_value=MagicMock(all=MagicMock(return_value=[after_msg])))),
    ]

    res = await repo.get_surrounding_messages(
        session=mock_session,
        chat_id=123,
        target_message_id=200,
        before_limit=5,
        after_limit=5,
    )

    assert [item["message_id"] for item in res] == [199, 200, 201]
    assert res[1]["speaker"] == "Bob"
    assert res[1]["user_id"] == 22
    assert res[2]["reply_to_message_id"] == 200


@pytest.mark.asyncio
async def test_message_repository_get_surrounding_messages_missing_target_and_clamping():
    """测试目标未入库时仍能取回前后邻居，且支持 0 限制与 MAX_CONTEXT_LIMIT 钳制"""
    repo = MessageRepository()
    mock_session = AsyncMock()

    before_msg = MagicMock(
        id=1,
        message_id=199,
        user_id=11,
        full_name="Alice",
        username="alice",
        text="before 1",
        created_at=datetime(2026, 9, 18, 11, 59, tzinfo=UTC),
        reply_to_message_id=None,
        is_bot=False,
        is_self=False,
    )
    after_msg = MagicMock(
        id=3,
        message_id=201,
        user_id=33,
        full_name="Charlie",
        username="charlie",
        text="after 1",
        created_at=datetime(2026, 9, 18, 12, 1, tzinfo=UTC),
        reply_to_message_id=200,
        is_bot=False,
        is_self=False,
    )

    mock_session.execute.side_effect = [
        MagicMock(scalar_one_or_none=MagicMock(return_value=None)),
        MagicMock(scalars=MagicMock(return_value=MagicMock(all=MagicMock(return_value=[before_msg])))),
        MagicMock(scalars=MagicMock(return_value=MagicMock(all=MagicMock(return_value=[after_msg])))),
    ]
    res = await repo.get_surrounding_messages(
        session=mock_session,
        chat_id=123,
        target_message_id=200,
        before_limit=999,
        after_limit=999,
    )
    assert [item["message_id"] for item in res] == [199, 201]
    # 校验 LIMIT 被钳制到 MAX_CONTEXT_LIMIT (50)
    before_stmt = mock_session.execute.call_args_list[1].args[0]
    after_stmt = mock_session.execute.call_args_list[2].args[0]
    assert before_stmt._limit_clause.value == MessageRepository.MAX_CONTEXT_LIMIT
    assert after_stmt._limit_clause.value == MessageRepository.MAX_CONTEXT_LIMIT

    # before_limit=0, after_limit=0 且 target 缺失时仅查 1 次并返回空
    mock_session2 = AsyncMock()
    mock_session2.execute.return_value = MagicMock(scalar_one_or_none=MagicMock(return_value=None))
    res_zero = await repo.get_surrounding_messages(
        session=mock_session2,
        chat_id=123,
        target_message_id=200,
        before_limit=0,
        after_limit=0,
    )
    assert res_zero == []
    assert mock_session2.execute.await_count == 1


@pytest.mark.asyncio
async def test_message_repository_get_message_context_zero_limits():
    """测试 before_limit 与 after_limit 为 0 时仅返回目标消息本身"""
    repo = MessageRepository()
    mock_session = AsyncMock()
    target_msg = MagicMock(
        message_id=50,
        full_name="Alice",
        username="alice",
        text="solo message",
        created_at=datetime(2026, 9, 18, 12, 0, tzinfo=UTC),
        reply_to_message_id=None,
    )
    mock_session.execute.return_value = MagicMock(
        scalar_one_or_none=MagicMock(return_value=target_msg)
    )

    res = await repo.get_message_context(
        session=mock_session,
        chat_id=123,
        message_id=50,
        before_limit=0,
        after_limit=0,
    )

    assert res["before_count"] == 0
    assert res["after_count"] == 0
    assert len(res["messages"]) == 1
    assert res["messages"][0]["message_id"] == 50
    assert res["messages"][0]["is_target"] is True


@pytest.mark.asyncio
async def test_exec_get_message_context_delegation():
    """测试 exec_get_message_context 执行器正确代理调用仓储层"""
    mock_session = AsyncMock()
    mock_repo = AsyncMock()
    mock_repo.get_message_context.return_value = {"target_message_id": 88, "messages": []}

    res = await exec_get_message_context(
        session=mock_session,
        chat_id=456,
        message_id=88,
        before_limit=10,
        after_limit=15,
        timezone_str="UTC",
        message_repo=mock_repo,
    )

    assert res["target_message_id"] == 88
    mock_repo.get_message_context.assert_awaited_once_with(
        session=mock_session,
        chat_id=456,
        message_id=88,
        before_limit=10,
        after_limit=15,
        timezone_str="UTC",
    )


@pytest.mark.asyncio
async def test_dispatch_tool_call_get_message_context_parameter_variations():
    """测试 dispatch_tool_call 调用 get_message_context 时的多形态参数解析与安全沙箱"""
    mock_session = AsyncMock()
    factory = FakeSessionFactory(mock_session)
    mock_repo = AsyncMock()
    mock_repo.get_message_context.return_value = {"ok": True}

    # 1. 显式 before_limit 与 after_limit
    await dispatch_tool_call(
        session_factory=factory,
        chat_id=123,
        func_name="get_message_context",
        args={"message_id": 100, "before_limit": 7, "after_limit": 8},
        message_repo=mock_repo,
    )
    call_kwargs1 = mock_repo.get_message_context.call_args[1]
    assert call_kwargs1["message_id"] == 100
    assert call_kwargs1["before_limit"] == 7
    assert call_kwargs1["after_limit"] == 8

    # 2. 别名 before / after 与字符串 message_id
    await dispatch_tool_call(
        session_factory=factory,
        chat_id=123,
        func_name="get_message_context",
        args={"message_id": "105", "before": "3", "after": "4"},
        message_repo=mock_repo,
    )
    call_kwargs2 = mock_repo.get_message_context.call_args[1]
    assert call_kwargs2["message_id"] == 105
    assert call_kwargs2["before_limit"] == 3
    assert call_kwargs2["after_limit"] == 4

    # 3. 单一 limit 同时应用于前后
    await dispatch_tool_call(
        session_factory=factory,
        chat_id=123,
        func_name="get_message_context",
        args={"message_id": 108, "limit": 6},
        message_repo=mock_repo,
    )
    call_kwargs3 = mock_repo.get_message_context.call_args[1]
    assert call_kwargs3["message_id"] == 108
    assert call_kwargs3["before_limit"] == 6
    assert call_kwargs3["after_limit"] == 6

    # 4. 非法 message_id (非数字或非正整数) 返回错误且不调数据库
    mock_repo.reset_mock()
    err_res = await dispatch_tool_call(
        session_factory=factory,
        chat_id=123,
        func_name="get_message_context",
        args={"message_id": "not_a_number"},
        message_repo=mock_repo,
    )
    assert "error" in err_res
    mock_repo.get_message_context.assert_not_called()

    err_res_zero = await dispatch_tool_call(
        session_factory=factory,
        chat_id=123,
        func_name="get_message_context",
        args={"message_id": 0},
        message_repo=mock_repo,
    )
    assert "error" in err_res_zero
    mock_repo.get_message_context.assert_not_called()

    # 5. 跨群伪造 chat_id 沙箱防御测试
    fake_args = {"chat_id": 999999, "message_id": 110}
    await dispatch_tool_call(
        session_factory=factory,
        chat_id=123,
        func_name="get_message_context",
        args=fake_args,
        message_repo=mock_repo,
    )
    assert "chat_id" not in fake_args
    call_kwargs5 = mock_repo.get_message_context.call_args[1]
    assert call_kwargs5["chat_id"] == 123

    # 6. 显式传入 0 确保不会因 falsy 判断错误退化为 fallback_limit
    await dispatch_tool_call(
        session_factory=factory,
        chat_id=123,
        func_name="get_message_context",
        args={"message_id": 115, "before_limit": 0, "after_limit": 8},
        message_repo=mock_repo,
    )
    call_kwargs6 = mock_repo.get_message_context.call_args[1]
    assert call_kwargs6["before_limit"] == 0
    assert call_kwargs6["after_limit"] == 8

    # 7. 传入 limit=0 确保前后均为 0
    await dispatch_tool_call(
        session_factory=factory,
        chat_id=123,
        func_name="get_message_context",
        args={"message_id": 116, "limit": 0},
        message_repo=mock_repo,
    )
    call_kwargs7 = mock_repo.get_message_context.call_args[1]
    assert call_kwargs7["before_limit"] == 0
    assert call_kwargs7["after_limit"] == 0

    # 8. 当 before_limit 为 None 时支持回退到别名 before (M3 修复验证)
    await dispatch_tool_call(
        session_factory=factory,
        chat_id=123,
        func_name="get_message_context",
        args={
            "message_id": 117,
            "before_limit": None,
            "before": 3,
            "after_limit": None,
            "after": 4,
        },
        message_repo=mock_repo,
    )
    call_kwargs8 = mock_repo.get_message_context.call_args[1]
    assert call_kwargs8["before_limit"] == 3
    assert call_kwargs8["after_limit"] == 4


@pytest.mark.asyncio
async def test_message_repository_get_message_context_clamping():
    """测试 MessageRepository.get_message_context 边界截断（单点收敛在仓储层）"""
    repo = MessageRepository()
    mock_session = AsyncMock()
    target_msg = MagicMock(
        message_id=50,
        full_name="Alice",
        username="alice",
        text="solo message",
        created_at=datetime(2026, 9, 18, 12, 0, tzinfo=UTC),
        reply_to_message_id=None,
    )
    mock_session.execute.side_effect = [
        MagicMock(scalar_one_or_none=MagicMock(return_value=target_msg)),
        MagicMock(scalars=MagicMock(return_value=MagicMock(all=MagicMock(return_value=[])))),
        MagicMock(scalars=MagicMock(return_value=MagicMock(all=MagicMock(return_value=[])))),
    ]

    await repo.get_message_context(
        session=mock_session,
        chat_id=123,
        message_id=50,
        before_limit=100,
        after_limit=-5,
    )

    # 验证实际执行 SQL 时 limit 被收口在 [0, MAX_CONTEXT_LIMIT]
    # execute 调用：0 为 target 消息，1 为 before 查询；
    # after_limit=-5 经 clamp 后为 0，触发 _fetch_messages_after 的 limit <= 0 短路返回，未发送第 3 次 SQL 执行
    assert mock_session.execute.call_count == 2
    before_stmt = mock_session.execute.call_args_list[1][0][0]
    compiled_params = before_stmt.compile().params
    # 严格断言参数绑定值被钳制为 MAX_CONTEXT_LIMIT=50
    assert any(v == 50 for v in compiled_params.values()), f"绑定参数中未找到 50: {compiled_params}"


@pytest.mark.asyncio
async def test_dispatch_tool_call_zero_limit_preservation():
    """测试 M1 修复：dispatcher 不会使用 falsy or 将显式传入的 limit=0 误转为默认值"""
    mock_session = AsyncMock()
    mock_msg_repo = AsyncMock()
    mock_msg_repo.search_chat_history.return_value = ([], False)
    mock_user_repo = AsyncMock()

    await dispatch_tool_call(
        session_factory=FakeSessionFactory(mock_session),
        chat_id=123,
        func_name="search_chat_history",
        args={
            "start_time": "2026-09-18T00:00:00+08:00",
            "end_time": "2026-09-18T23:59:59+08:00",
            "limit": 0,
        },
        message_repo=mock_msg_repo,
        user_repo=mock_user_repo,
    )
    assert mock_msg_repo.search_chat_history.call_args[1]["limit"] == 0
