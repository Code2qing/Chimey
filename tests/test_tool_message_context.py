from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.db.repositories.message import MessageRepository
from src.services.tools import dispatch_tool_call
from tests.conftest import FakeSessionFactory


def _mock_msg(
    message_id: int,
    full_name: str,
    text: str,
    minute: int,
    *,
    reply_to: int | None = None,
    row_id: int = 1,
    user_id: int = 11,
):
    return MagicMock(
        id=row_id,
        message_id=message_id,
        user_id=user_id,
        full_name=full_name,
        username=full_name.lower(),
        text=text,
        created_at=datetime(2026, 9, 18, 12, minute, tzinfo=UTC),
        reply_to_message_id=reply_to,
        is_bot=False,
        is_self=False,
    )


@pytest.mark.asyncio
async def test_message_repository_get_message_context_full_behavior():
    """验证 MessageRepository.get_message_context 正常拼装、不存在报错、0 限制与上限钳制。"""
    repo = MessageRepository()

    # 1. 正常时序拼装 198 -> 199 -> 200 (target) -> 201
    sess1 = AsyncMock()
    m198 = _mock_msg(198, "Alice", "before 1", 0)
    m199 = _mock_msg(199, "Charlie", "before 2", 1)
    m200 = _mock_msg(200, "Bob", "target message", 2)
    m201 = _mock_msg(201, "David", "after 1", 3, reply_to=200)
    sess1.execute.side_effect = [
        MagicMock(one_or_none=MagicMock(return_value=(m200, "Bob", "bob"))),
        MagicMock(fetchall=MagicMock(return_value=[(m199, "Charlie", "charlie"), (m198, "AliceNew", "alice")])),
        MagicMock(fetchall=MagicMock(return_value=[(m201, "David", "david")])),
    ]
    res = await repo.get_message_context(
        session=sess1, chat_id=123, message_id=200, before_limit=2, after_limit=1, timezone_str="Asia/Shanghai"
    )
    assert res["target_message_id"] == 200 and res["target_message"]["is_target"] is True
    assert res["before_count"] == 2 and res["after_count"] == 1
    assert [m["message_id"] for m in res["messages"]] == [198, 199, 200, 201]
    assert [m["is_target"] for m in res["messages"]] == [False, False, True, False]
    assert res["messages"][3]["reply_to_message_id"] == 200

    # 2. 目标不存在返回结构化错误
    sess2 = AsyncMock()
    sess2.execute.return_value = MagicMock(one_or_none=MagicMock(return_value=None))
    missing = await repo.get_message_context(session=sess2, chat_id=123, message_id=9999, before_limit=5, after_limit=5)
    assert "9999" in missing["error"] and missing["target_message"] is None and missing["messages"] == []

    # 3. before_limit=0, after_limit=0 仅返回目标本身
    sess3 = AsyncMock()
    m50 = _mock_msg(50, "Alice", "solo", 0)
    sess3.execute.return_value = MagicMock(one_or_none=MagicMock(return_value=(m50, "Alice", "alice")))
    solo = await repo.get_message_context(session=sess3, chat_id=123, message_id=50, before_limit=0, after_limit=0)
    assert solo["before_count"] == 0 and solo["after_count"] == 0
    assert [m["message_id"] for m in solo["messages"]] == [50]

    # 4. 超界 limit 钳制至 MAX_CONTEXT_LIMIT=50，负值截断为 0 跳过 after 查询
    sess4 = AsyncMock()
    sess4.execute.side_effect = [
        MagicMock(one_or_none=MagicMock(return_value=(m50, "Alice", "alice"))),
        MagicMock(fetchall=MagicMock(return_value=[])),
    ]
    await repo.get_message_context(session=sess4, chat_id=123, message_id=50, before_limit=100, after_limit=-5)
    assert sess4.execute.call_count == 2
    compiled_params = sess4.execute.call_args_list[1][0][0].compile().params
    assert any(v == MessageRepository.MAX_CONTEXT_LIMIT for v in compiled_params.values())


@pytest.mark.asyncio
async def test_message_repository_get_surrounding_messages():
    """验证 get_surrounding_messages 正常时序返回、目标缺失时补邻居、0 限制与上限钳制。"""
    repo = MessageRepository()
    m199 = _mock_msg(199, "Alice", "before 1", 0, row_id=1, user_id=11)
    m200 = _mock_msg(200, "Bob", "target message", 1, row_id=2, user_id=22)
    m201 = _mock_msg(201, "Charlie", "after 1", 2, reply_to=200, row_id=3, user_id=33)

    # 1. 目标存在
    sess1 = AsyncMock()
    sess1.execute.side_effect = [
        MagicMock(one_or_none=MagicMock(return_value=(m200, "Bob", "bob"))),
        MagicMock(fetchall=MagicMock(return_value=[(m199, "Alice", "alice")])),
        MagicMock(fetchall=MagicMock(return_value=[(m201, "Charlie", "charlie")])),
    ]
    res = await repo.get_surrounding_messages(
        session=sess1, chat_id=123, target_message_id=200, before_limit=5, after_limit=5
    )
    assert [item["message_id"] for item in res] == [199, 200, 201]
    assert res[1]["speaker"] == "Bob" and res[1]["user_id"] == 22 and res[2]["reply_to_message_id"] == 200

    # 2. 目标未入库但仍拉取前后邻居，且 limit 钳制至 MAX_CONTEXT_LIMIT
    sess2 = AsyncMock()
    sess2.execute.side_effect = [
        MagicMock(one_or_none=MagicMock(return_value=None)),
        MagicMock(fetchall=MagicMock(return_value=[(m199, "Alice", "alice")])),
        MagicMock(fetchall=MagicMock(return_value=[(m201, "Charlie", "charlie")])),
    ]
    res_miss = await repo.get_surrounding_messages(
        session=sess2, chat_id=123, target_message_id=200, before_limit=999, after_limit=999
    )
    assert [item["message_id"] for item in res_miss] == [199, 201]
    assert sess2.execute.call_args_list[1].args[0]._limit_clause.value == MessageRepository.MAX_CONTEXT_LIMIT
    assert sess2.execute.call_args_list[2].args[0]._limit_clause.value == MessageRepository.MAX_CONTEXT_LIMIT

    # 3. 0 限制且目标缺失仅查 1 次返回空
    sess3 = AsyncMock()
    sess3.execute.return_value = MagicMock(one_or_none=MagicMock(return_value=None))
    assert await repo.get_surrounding_messages(
        session=sess3, chat_id=123, target_message_id=200, before_limit=0, after_limit=0
    ) == []
    assert sess3.execute.await_count == 1


@pytest.mark.asyncio
async def test_dispatch_tool_call_get_message_context_parameter_variations():
    """验证 dispatch_tool_call 调用 get_message_context 的多形态参数解析、0 保留与跨群沙箱防御。"""
    factory = FakeSessionFactory(AsyncMock())
    mock_repo = AsyncMock()
    mock_repo.get_message_context.return_value = {"ok": True}

    cases = [
        ({"message_id": 100, "before_limit": 7, "after_limit": 8}, 100, 7, 8),
        ({"message_id": "105", "before": "3", "after": "4"}, 105, 3, 4),
        ({"message_id": 108, "limit": 6}, 108, 6, 6),
        ({"message_id": 115, "before_limit": 0, "after_limit": 8}, 115, 0, 8),
        ({"message_id": 116, "limit": 0}, 116, 0, 0),
        ({"message_id": 117, "before_limit": None, "before": 3, "after_limit": None, "after": 4}, 117, 3, 4),
    ]
    for args, exp_mid, exp_before, exp_after in cases:
        await dispatch_tool_call(
            session_factory=factory, chat_id=123, func_name="get_message_context", args=args, message_repo=mock_repo
        )
        kw = mock_repo.get_message_context.call_args.kwargs
        assert (kw["message_id"], kw["before_limit"], kw["after_limit"]) == (exp_mid, exp_before, exp_after)

    # 非法 message_id 拦截且不查库
    mock_repo.reset_mock()
    for bad_mid in ("not_a_number", 0):
        err_res = await dispatch_tool_call(
            session_factory=factory, chat_id=123, func_name="get_message_context",
            args={"message_id": bad_mid}, message_repo=mock_repo,
        )
        assert "error" in err_res
    mock_repo.get_message_context.assert_not_called()

    # 跨群伪造 chat_id 沙箱防御
    fake_args = {"chat_id": 999999, "message_id": 110}
    await dispatch_tool_call(
        session_factory=factory, chat_id=123, func_name="get_message_context", args=fake_args, message_repo=mock_repo
    )
    assert "chat_id" not in fake_args
    assert mock_repo.get_message_context.call_args.kwargs["chat_id"] == 123
