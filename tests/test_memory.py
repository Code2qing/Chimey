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
    row_reply1 = MagicMock(id=1, message_id=10, full_name="Alice", text="Root question", created_at=t1, is_bot_reply=False)
    row_reply2 = MagicMock(id=2, message_id=11, full_name="Bot", text="Bot answer", created_at=t2, is_bot_reply=True)
    tree_res = MagicMock()
    tree_res.fetchall.return_value = [row_reply1, row_reply2]

    # 模拟最近消息返回 2 条消息 (id: 11 重复, 12 新消息)
    msg2 = MagicMock(id=2, message_id=11, full_name="Bot", username="bot", text="Bot answer", created_at=t2, is_bot_reply=True)
    msg3 = MagicMock(id=3, message_id=12, full_name="Bob", username="bob", text="Followup question", created_at=t3, is_bot_reply=False)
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

    # 验证第三方 Bot 的消息依然作为外部历史事实传入 (role="user")，并在昵称后增加 [Bot] 标识
    assert context[1]["role"] == "user"
    assert "Bot [Bot]: Bot answer" in context[1]["content"]

    assert context[2]["role"] == "user"
    assert "Followup question" in context[2]["content"]
