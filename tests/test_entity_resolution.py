from unittest.mock import AsyncMock, MagicMock

import pytest

from src.db.models import User
from src.db.repositories.chunk import DialogueChunkRepository
from src.db.repositories.user import UserRepository
from src.services.tools import exec_search_chat_history


@pytest.mark.asyncio
async def test_user_repository_upsert_and_resolve():
    repo = UserRepository()
    mock_session = AsyncMock()

    # 1. 模拟首次插入用户 "张三"
    mock_session.execute.return_value = MagicMock(
        scalars=MagicMock(return_value=MagicMock(all=MagicMock(return_value=[])))
    )

    await repo.upsert_users_batch(
        mock_session,
        [{"user_id": 987654321, "full_name": "张三", "username": "zhangsan"}],
    )
    mock_session.execute.assert_called()

    # 2. 模拟用户改名为 "张大仙" 并更换 handle 为 "daxian_tg"
    existing_user = User(
        user_id=987654321,
        current_full_name="张三",
        current_username="zhangsan",
        historical_names=["张三"],
        historical_usernames=["zhangsan"],
    )
    mock_session.execute.return_value = MagicMock(
        scalars=MagicMock(return_value=MagicMock(all=MagicMock(return_value=[existing_user])))
    )

    await repo.upsert_users_batch(
        mock_session,
        [{"user_id": 987654321, "full_name": "张大仙", "username": "daxian_tg"}],
    )

    # 3. 模拟通过旧名字 "张三" 反查实体
    mock_session.execute.return_value = MagicMock(
        scalars=MagicMock(return_value=MagicMock(all=MagicMock(return_value=[existing_user])))
    )
    matched_users = await repo.resolve_user_by_name(mock_session, "张三")
    assert len(matched_users) == 1
    assert matched_users[0].user_id == 987654321


@pytest.mark.asyncio
async def test_search_chat_history_with_entity_resolution():
    mock_session = AsyncMock()

    # 模拟 UserRepository 能识别出 "张大仙" 对应的全局 ID 是 987654321，曾用名包括 "张三"
    target_user = User(
        user_id=987654321,
        current_full_name="张大仙",
        current_username="daxian",
        historical_names=["张大仙", "张三"],
        historical_usernames=["daxian", "zhangsan"],
    )
    mock_user_repo = AsyncMock()
    mock_user_repo.resolve_user_by_name.return_value = [target_user]

    # 模拟 MessageRepository 用 user_id=987654321 搜到了当时叫 "张三" 发出的消息
    mock_message_repo = AsyncMock()
    mock_message_repo.search_chat_history.return_value = (
        [{"speaker": "张三", "text": "当年我推荐过 4090", "time": "2026-01-01 10:00:00"}],
        False,
    )

    result = await exec_search_chat_history(
        session=mock_session,
        chat_id=123,
        start_time="2026-01-01T00:00:00+08:00",
        end_time="2026-01-01T23:59:59+08:00",
        speaker_name="张大仙",
        message_repo=mock_message_repo,
        user_repo=mock_user_repo,
    )

    # 验证 MessageRepository 被调用时传入了对齐出的不可变 user_ids
    mock_message_repo.search_chat_history.assert_called_once_with(
        session=mock_session,
        chat_id=123,
        start_time="2026-01-01T00:00:00+08:00",
        end_time="2026-01-01T23:59:59+08:00",
        user_ids=[987654321],
        keywords=None,
        limit=50,
        order="asc",
        after_message_id=None,
        before_message_id=None,
        timezone_str="Asia/Shanghai",
    )

    # 验证返回了 entity_resolution 元数据供 LLM 做消除归因混淆
    assert "entity_resolution" in result
    assert result["entity_resolution"]["current_name"] == "张大仙"
    assert "张三" in result["entity_resolution"]["historical_names"]
    assert len(result["messages"]) == 1
    assert result["messages"][0]["speaker"] == "张三"


@pytest.mark.asyncio
async def test_chunk_repository_participant_filtering():
    mock_session = AsyncMock()
    repo = DialogueChunkRepository()

    # 验证传入 participant_user_id 时能生成对应 contains 查询
    mock_res = MagicMock(fetchall=MagicMock(return_value=[]))
    mock_session.execute.return_value = mock_res

    await repo.vector_search(
        session=mock_session,
        chat_id=123,
        query_vector=[0.1] * 1024,
        participant_user_id=987654321,
    )

    assert mock_session.execute.await_count == 2
    set_sql = str(mock_session.execute.call_args_list[0][0][0])
    assert "SET LOCAL hnsw.iterative_scan = relaxed_order" in set_sql
    stmt = mock_session.execute.call_args_list[1][0][0]
    # compiled query contains participant_user_ids
    assert "participant_user_ids" in str(stmt)
