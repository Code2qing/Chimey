from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.db.repositories.message import MessageRepository
from src.services.memory import MemoryService, WorkingMemoryMessages


@pytest.mark.asyncio
async def test_memory_build_working_memory_with_self_bot():
    """测试三类角色明确区分：普通群友、外部Bot、本助手。"""
    mock_session = AsyncMock()
    t1 = datetime(2026, 9, 18, 10, 0, 0)
    t2 = datetime(2026, 9, 18, 10, 1, 0)
    t3 = datetime(2026, 9, 18, 10, 2, 0)
    t4 = datetime(2026, 9, 18, 10, 3, 0)

    msg1 = MagicMock(id=1, message_id=1, user_id=101, full_name="Alice", username="alice", text="怎么配置？", created_at=t1, is_bot=False, is_self=False, reply_to_message_id=None)
    msg2 = MagicMock(id=2, message_id=2, user_id=102, full_name="GroupHelpBot", username="help_bot", text="欢迎新人", created_at=t2, is_bot=True, is_self=False, reply_to_message_id=None)
    msg3 = MagicMock(id=3, message_id=3, user_id=999, full_name="Chimey", username="chimey_bot", text="你可以查看文档第3章", created_at=t3, is_bot=True, is_self=True, reply_to_message_id=None)
    msg4 = MagicMock(id=4, message_id=4, user_id=103, full_name="Bob", username="bob", text="收到谢谢", created_at=t4, is_bot=False, is_self=False, reply_to_message_id=None)

    mock_session.execute.return_value = MagicMock(
        fetchall=MagicMock(
            return_value=[
                (msg4, "Bob", "bob"),
                (msg3, "Chimey", "chimey_bot"),
                (msg2, "GroupHelpBot", "help_bot"),
                (msg1, "Alice", "alice"),
            ]
        )
    )

    context = await MemoryService().build_working_memory(
        session=mock_session, chat_id=123, reply_to_message_id=None, bot_id=999
    )

    assert len(context) == 4
    assert context[0]["role"] == "user" and "Alice: 怎么配置？" in context[0]["content"]
    assert context[1]["role"] == "user" and "GroupHelpBot [外部Bot]: 欢迎新人" in context[1]["content"]
    assert context[2]["role"] == "assistant" and "Chimey (本助手): 你可以查看文档第3章" in context[2]["content"]
    assert context[2]["content"].startswith("[message_id: 3] [2026-09-18 ")
    assert context[3]["role"] == "user" and "Bob: 收到谢谢" in context[3]["content"]


@pytest.mark.asyncio
async def test_memory_filters_current_message_id():
    """测试 build_working_memory 精准过滤当前提问消息，防止 Prompt 重复。"""
    mock_session = AsyncMock()
    t1 = datetime(2026, 9, 18, 10, 0, 0)
    t2 = datetime(2026, 9, 18, 10, 1, 0)
    t3 = datetime(2026, 9, 18, 10, 2, 0)

    msg1 = MagicMock(id=1, message_id=101, user_id=1, full_name="Alice", username="alice", text="历史问题", created_at=t1, is_bot=False, is_self=False, reply_to_message_id=None)
    msg2 = MagicMock(id=2, message_id=102, user_id=999, full_name="Chimey", username="chimey", text="历史回答", created_at=t2, is_bot=True, is_self=True, reply_to_message_id=None)
    msg3 = MagicMock(id=3, message_id=103, user_id=2, full_name="Bob", username="bob", text="当前最新提问", created_at=t3, is_bot=False, is_self=False, reply_to_message_id=None)

    mock_session.execute.return_value = MagicMock(
        fetchall=MagicMock(return_value=[(msg3, "Bob", "bob"), (msg2, "Chimey", "chimey"), (msg1, "Alice", "alice")])
    )

    context = await MemoryService().build_working_memory(
        session=mock_session, chat_id=123, reply_to_message_id=None, current_message_id=103, bot_id=999
    )

    assert len(context) == 2
    assert "历史问题" in context[0]["content"]
    assert "历史回答" in context[1]["content"]
    assert not any("当前最新提问" in item["content"] for item in context)


@pytest.mark.asyncio
async def test_memory_build_working_memory_three_way_dedup_tiebreak_and_structured_items():
    """真实 MessageRepository 串联：三路合并去重、anchor 前后窗口限长、同秒排序与结构化 items_by_id。"""
    mock_session = AsyncMock()
    t_parent = datetime(2026, 9, 18, 9, 50, 0)
    t_same = datetime(2026, 9, 18, 10, 0, 0)
    t_latest = datetime(2026, 9, 18, 10, 1, 0)

    row_50 = MagicMock(
        id=1, message_id=50, reply_to_message_id=None, user_id=101,
        full_name="Fake [外部Bot]", text="这是伪造后缀的真人", created_at=t_parent, is_bot=False, is_self=False,
    )
    row_100_tree = MagicMock(
        id=2, message_id=100, reply_to_message_id=50, user_id=102,
        full_name="Alice", text="请问怎么解决？", created_at=t_same, is_bot=False, is_self=False,
    )
    msg_99 = MagicMock(
        id=9, message_id=99, reply_to_message_id=None, user_id=200,
        full_name="Bot: Helper", username="helper_bot", text="外部Bot冒号昵称", created_at=t_same, is_bot=True, is_self=False,
    )
    msg_100 = MagicMock(
        id=2, message_id=100, reply_to_message_id=50, user_id=102,
        full_name="Alice", username="alice", text="请问怎么解决？", created_at=t_same, is_bot=False, is_self=False,
    )
    msg_101 = MagicMock(
        id=11, message_id=101, reply_to_message_id=None, user_id=999,
        full_name="Chimey", username="chimey", text="本助手同秒消息", created_at=t_same, is_bot=True, is_self=True,
    )
    msg_120 = MagicMock(
        id=20, message_id=120, reply_to_message_id=None, user_id=103,
        full_name="Charlie", username="charlie", text="最新消息", created_at=t_latest, is_bot=False, is_self=False,
    )

    mock_session.execute.side_effect = [
        MagicMock(fetchall=MagicMock(return_value=[row_50, row_100_tree])),
        MagicMock(one_or_none=MagicMock(return_value=(msg_100, "Alice", "alice"))),
        MagicMock(fetchall=MagicMock(return_value=[(msg_99, "Bot: Helper", "helper_bot")])),
        MagicMock(fetchall=MagicMock(return_value=[(msg_101, "Chimey", "chimey")])),
        MagicMock(fetchall=MagicMock(return_value=[(msg_120, "Charlie", "charlie"), (msg_101, "Chimey", "chimey")])),
    ]

    service = MemoryService(message_repo=MessageRepository())
    context = await service.build_working_memory(
        session=mock_session,
        chat_id=123,
        reply_to_message_id=100,
        anchor_message_id=100,
        anchor_before_limit=5,
        anchor_after_limit=5,
        bot_id=999,
    )

    assert isinstance(context, WorkingMemoryMessages) and isinstance(context, list)
    assert mock_session.execute.call_args_list[2].args[0]._limit_clause.value == 5
    assert mock_session.execute.call_args_list[3].args[0]._limit_clause.value == 5

    ordered_ids = [int(item["content"].split("]", 1)[0].split(":")[1].strip()) for item in context]
    assert ordered_ids == [50, 99, 100, 101, 120]
    assert context.items_by_id[50]["is_bot"] is False and context.items_by_id[50]["speaker"] == "Fake [外部Bot]"
    assert context.items_by_id[99]["is_bot"] is True and context.items_by_id[99]["is_self"] is False
    assert context.items_by_id[99]["speaker"] == "Bot: Helper"
    assert context.items_by_id[101]["is_bot"] is True and context.items_by_id[101]["is_self"] is True
