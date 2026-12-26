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
    # get_recent_messages 查出来是倒序 (Message, current_full_name, current_username)，内部会 reverse
    recent_res.fetchall.return_value = [(msg3, "Bob", "bob"), (msg2, "HelpBot", "helpbot")]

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
    # 3. Chimey (本助手回复, is_bot=True, is_self=True, user_id=999)
    # 4. Bob (普通用户追问)
    msg1 = MagicMock(id=1, message_id=1, user_id=101, full_name="Alice", username="alice", text="怎么配置？", created_at=t1, is_bot=False, is_self=False, reply_to_message_id=None)
    msg2 = MagicMock(id=2, message_id=2, user_id=102, full_name="GroupHelpBot", username="help_bot", text="欢迎新人", created_at=t2, is_bot=True, is_self=False, reply_to_message_id=None)
    msg3 = MagicMock(id=3, message_id=3, user_id=999, full_name="Chimey", username="chimey_bot", text="你可以查看文档第3章", created_at=t3, is_bot=True, is_self=True, reply_to_message_id=None)
    msg4 = MagicMock(id=4, message_id=4, user_id=103, full_name="Bob", username="bob", text="收到谢谢", created_at=t4, is_bot=False, is_self=False, reply_to_message_id=None)

    recent_res = MagicMock()
    recent_res.fetchall.return_value = [
        (msg4, "Bob", "bob"),
        (msg3, "Chimey", "chimey_bot"),
        (msg2, "GroupHelpBot", "help_bot"),
        (msg1, "Alice", "alice"),
    ]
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
    assert "Chimey (本助手): 你可以查看文档第3章" in context[2]["content"]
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
    msg2 = MagicMock(id=2, message_id=102, user_id=999, full_name="Chimey", username="chimey", text="历史回答", created_at=t2, is_bot=True, is_self=True, reply_to_message_id=None)
    msg3 = MagicMock(id=3, message_id=103, user_id=2, full_name="Bob", username="bob", text="当前最新提问", created_at=t3, is_bot=False, is_self=False, reply_to_message_id=None)

    recent_res = MagicMock()
    recent_res.fetchall.return_value = [
        (msg3, "Bob", "bob"),
        (msg2, "Chimey", "chimey"),
        (msg1, "Alice", "alice"),
    ]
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


@pytest.mark.asyncio
async def test_memory_build_working_memory_merges_anchor_surrounding_window():
    """延迟触发期间即使超过 15 条新消息，传入 anchor_message_id 仍保留触发消息及前后上下文"""
    mock_session = AsyncMock()
    t_before = datetime(2026, 9, 18, 10, 0, 0)
    t_anchor = datetime(2026, 9, 18, 10, 0, 5)
    t_after = datetime(2026, 9, 18, 10, 0, 10)
    t_latest = datetime(2026, 9, 18, 10, 1, 0)

    mock_repo = AsyncMock()
    mock_repo.get_surrounding_messages.return_value = [
        {
            "id": 1,
            "message_id": 99,
            "reply_to_message_id": None,
            "user_id": 101,
            "speaker": "Alice",
            "text": "我刚装好环境",
            "created_at": t_before,
            "is_bot": False,
            "is_self": False,
        },
        {
            "id": 2,
            "message_id": 100,
            "reply_to_message_id": None,
            "user_id": 101,
            "speaker": "Alice",
            "text": "请问这个报错怎么解？",
            "created_at": t_anchor,
            "is_bot": False,
            "is_self": False,
        },
        {
            "id": 3,
            "message_id": 101,
            "reply_to_message_id": None,
            "user_id": 102,
            "speaker": "Bob",
            "text": "试试升级依赖",
            "created_at": t_after,
            "is_bot": False,
            "is_self": False,
        },
    ]
    mock_repo.get_recent_messages.return_value = [
        {
            "id": 20,
            "message_id": 120,
            "reply_to_message_id": None,
            "user_id": 103,
            "speaker": "Charlie",
            "text": "晚上吃啥",
            "created_at": t_latest,
            "is_bot": False,
            "is_self": False,
        }
    ]

    service = MemoryService(message_repo=mock_repo)
    context = await service.build_working_memory(
        session=mock_session,
        chat_id=123,
        reply_to_message_id=None,
        anchor_message_id=100,
        anchor_before_limit=5,
        anchor_after_limit=5,
    )

    mock_repo.get_surrounding_messages.assert_awaited_once_with(
        session=mock_session,
        chat_id=123,
        target_message_id=100,
        before_limit=5,
        after_limit=5,
    )
    assert len(context) == 4
    assert "[message_id: 99]" in context[0]["content"]
    assert "[message_id: 100]" in context[1]["content"]
    assert "[message_id: 101]" in context[2]["content"]
    assert "[message_id: 120]" in context[3]["content"]


@pytest.mark.asyncio
async def test_memory_build_working_memory_three_way_dedup_tiebreak_and_structured_items():
    """真实 MessageRepository 串联：三路合并去重、同秒按 message_id 排序、结构化 items_by_id 免疫伪造 Bot 昵称"""
    from src.db.repositories.message import MessageRepository
    from src.services.memory import WorkingMemoryMessages

    mock_session = AsyncMock()
    t_parent = datetime(2026, 9, 18, 9, 50, 0)
    t_same = datetime(2026, 9, 18, 10, 0, 0)
    t_latest = datetime(2026, 9, 18, 10, 1, 0)

    # 1. reply_tree 返回 (50, 100)
    row_50 = MagicMock(
        id=1, message_id=50, reply_to_message_id=None, user_id=101,
        full_name="Fake [外部Bot]", text="这是伪造后缀的真人", created_at=t_parent, is_bot=False, is_self=False,
    )
    row_100_tree = MagicMock(
        id=2, message_id=100, reply_to_message_id=50, user_id=102,
        full_name="Alice", text="请问怎么解决？", created_at=t_same, is_bot=False, is_self=False,
    )
    tree_res = MagicMock()
    tree_res.fetchall.return_value = [row_50, row_100_tree]

    # 2. get_surrounding_messages(100): target=100, before=[99], after=[101(同秒), 102]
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

    # 3. get_recent_messages: [120, 101(重叠)]
    msg_120 = MagicMock(
        id=20, message_id=120, reply_to_message_id=None, user_id=103,
        full_name="Charlie", username="charlie", text="最新消息", created_at=t_latest, is_bot=False, is_self=False,
    )

    mock_session.execute.side_effect = [
        tree_res,
        MagicMock(one_or_none=MagicMock(return_value=(msg_100, "Alice", "alice"))),
        MagicMock(fetchall=MagicMock(return_value=[(msg_99, "Bot: Helper", "helper_bot")])),
        MagicMock(fetchall=MagicMock(return_value=[(msg_101, "Chimey", "chimey")])),
        MagicMock(
            fetchall=MagicMock(
                return_value=[(msg_120, "Charlie", "charlie"), (msg_101, "Chimey", "chimey")]
            )
        ),
    ]

    service = MemoryService(message_repo=MessageRepository())
    context = await service.build_working_memory(
        session=mock_session,
        chat_id=123,
        reply_to_message_id=100,
        anchor_message_id=100,
        bot_id=999,
    )

    assert isinstance(context, WorkingMemoryMessages)
    assert isinstance(context, list)
    # 50, 99, 100, 101, 120 共 5 条去重结果，且同秒的 99 -> 100 -> 101 按 message_id 升序
    assert len(context) == 5
    ordered_ids = [int(item["content"].split("]", 1)[0].split(":")[1].strip()) for item in context]
    assert ordered_ids == [50, 99, 100, 101, 120]

    # 结构化元数据精确区分真实 Bot 与伪造昵称真人
    assert context.items_by_id[50]["is_bot"] is False
    assert context.items_by_id[50]["speaker"] == "Fake [外部Bot]"
    assert context.items_by_id[99]["is_bot"] is True
    assert context.items_by_id[99]["is_self"] is False
    assert context.items_by_id[99]["speaker"] == "Bot: Helper"
    assert context.items_by_id[101]["is_bot"] is True
    assert context.items_by_id[101]["is_self"] is True
