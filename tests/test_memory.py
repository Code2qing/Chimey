from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.services.memory import MemoryService


@pytest.mark.asyncio
async def test_memory_build_working_memory_merge():
    mock_session = AsyncMock()

    t1 = datetime(2026, 9, 18, 10, 0, 0)
    t2 = datetime(2026, 9, 18, 10, 5, 0)
    t3 = datetime(2026, 9, 18, 10, 10, 0)

    # 模拟递归 Reply Tree 返回 2 条消息 (id: 10, 11)
    row_reply1 = MagicMock(id=1, message_id=10, user_id=1001, full_name="Alice", text="Root question", created_at=t1, is_bot=False, is_self=False)
    row_reply2 = MagicMock(id=2, message_id=11, user_id=1002, full_name="HelpBot", text="External bot announcement", created_at=t2, is_bot=True, is_self=False)
    tree_res = MagicMock()
    tree_res.fetchall.return_value = [row_reply1, row_reply2]

    # 模拟最近消息返回 2 条消息 (id: 11 重复, 12 新消息)
    msg2 = MagicMock(id=2, message_id=11, user_id=1002, full_name="HelpBot", username="helpbot", text="External bot announcement", created_at=t2, is_bot=True, is_self=False)
    msg3 = MagicMock(id=3, message_id=12, user_id=1003, full_name="Bob", username="bob", text="Followup question", created_at=t3, is_bot=False, is_self=False)
    recent_res = MagicMock()
    # get_recent_messages 查出来是倒序，内部会 reverse
    recent_res.scalars.return_value.all.return_value = [msg3, msg2]

    mock_session.execute.side_effect = [tree_res, recent_res]

    service = MemoryService()
    context = await service.build_working_memory(
        session=mock_session,
        chat_id=123,
        reply_to_message_id=11,
    )

    # 验证去重后共有 3 条消息，且按时间正序排列
    assert len(context) == 3
    assert context[0]["role"] == "user"
    assert "Root question" in context[0]["content"]

    # 验证第三方外部 Bot 的消息增加 [外部Bot] 标识
    assert context[1]["role"] == "user"
    assert "HelpBot [外部Bot]: External bot announcement" in context[1]["content"]

    assert context[2]["role"] == "user"
    assert "Followup question" in context[2]["content"]


@pytest.mark.asyncio
async def test_memory_build_working_memory_with_self_bot():
    """测试三类角色明确区分：普通群友、外部Bot、本助手"""
    mock_session = AsyncMock()

    t1 = datetime(2026, 9, 18, 10, 0, 0)
    t2 = datetime(2026, 9, 18, 10, 1, 0)
    t3 = datetime(2026, 9, 18, 10, 2, 0)
    t4 = datetime(2026, 9, 18, 10, 3, 0)

    # 消息流水：
    # 1. Alice (普通用户)
    # 2. GroupHelpBot (外部 Bot, is_bot=True, is_self=False)
    # 3. Memoflow (本助手回复, is_bot=True, is_self=True, user_id=999)
    # 4. Bob (普通用户追问)
    msg1 = MagicMock(id=1, message_id=1, user_id=101, full_name="Alice", username="alice", text="怎么配置？", created_at=t1, is_bot=False, is_self=False, reply_to_message_id=None)
    msg2 = MagicMock(id=2, message_id=2, user_id=102, full_name="GroupHelpBot", username="help_bot", text="欢迎新人", created_at=t2, is_bot=True, is_self=False, reply_to_message_id=None)
    msg3 = MagicMock(id=3, message_id=3, user_id=999, full_name="Memoflow", username="memoflow_bot", text="你可以查看文档第3章", created_at=t3, is_bot=True, is_self=True, reply_to_message_id=None)
    msg4 = MagicMock(id=4, message_id=4, user_id=103, full_name="Bob", username="bob", text="收到谢谢", created_at=t4, is_bot=False, is_self=False, reply_to_message_id=None)

    recent_res = MagicMock()
    recent_res.scalars.return_value.all.return_value = [msg4, msg3, msg2, msg1]
    mock_session.execute.return_value = recent_res

    service = MemoryService()
    context = await service.build_working_memory(
        session=mock_session,
        chat_id=123,
        reply_to_message_id=None,
        bot_id=999,
    )

    assert len(context) == 4
    # 1. 普通用户
    assert context[0]["role"] == "user"
    assert "Alice: 怎么配置？" in context[0]["content"]
    # 2. 外部 Bot
    assert context[1]["role"] == "user"
    assert "GroupHelpBot [外部Bot]: 欢迎新人" in context[1]["content"]
    # 3. 本助手 (无论通过 is_self=True 还是 user_id == bot_id 识别，role 均为 assistant，并包含绝对时间与官方群昵称)
    assert context[2]["role"] == "assistant"
    assert "Memoflow (本助手): 你可以查看文档第3章" in context[2]["content"]
    assert context[2]["content"].startswith("[message_id: 3] [2026-09-18 ")
    # 4. 普通用户
    assert context[3]["role"] == "user"
    assert "Bob: 收到谢谢" in context[3]["content"]


@pytest.mark.asyncio
async def test_memory_filters_current_message_id():
    """测试 build_working_memory 能够精准过滤掉当前正在处理的提问消息，防止 Prompt 重复"""
    mock_session = AsyncMock()

    t1 = datetime(2026, 9, 18, 10, 0, 0)
    t2 = datetime(2026, 9, 18, 10, 1, 0)
    t3 = datetime(2026, 9, 18, 10, 2, 0)

    # 模拟 IngestionWorker 极速落库：messages 表里已经有了当前触发提问的消息 (message_id: 103)
    msg1 = MagicMock(id=1, message_id=101, user_id=1, full_name="Alice", username="alice", text="历史问题", created_at=t1, is_bot=False, is_self=False, reply_to_message_id=None)
    msg2 = MagicMock(id=2, message_id=102, user_id=999, full_name="Memoflow", username="memoflow", text="历史回答", created_at=t2, is_bot=True, is_self=True, reply_to_message_id=None)
    msg3 = MagicMock(id=3, message_id=103, user_id=2, full_name="Bob", username="bob", text="当前最新提问", created_at=t3, is_bot=False, is_self=False, reply_to_message_id=None)

    recent_res = MagicMock()
    recent_res.scalars.return_value.all.return_value = [msg3, msg2, msg1]
    mock_session.execute.return_value = recent_res

    service = MemoryService()
    # 指定 current_message_id=103
    context = await service.build_working_memory(
        session=mock_session,
        chat_id=123,
        reply_to_message_id=None,
        current_message_id=103,
        bot_id=999,
    )

    # 验证 msg3 (message_id: 103) 被严格剔除，只保留之前的真实历史
    assert len(context) == 2
    assert "历史问题" in context[0]["content"]
    assert "历史回答" in context[1]["content"]
    assert not any("当前最新提问" in item["content"] for item in context)
