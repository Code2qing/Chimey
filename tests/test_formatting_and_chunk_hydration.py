"""测试发言人现名/当时名拼接、历史导入保护、users 短路筛选及分块按区间动态回查拼装。"""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.db.models import User
from src.db.repositories.chunk_hydration import hydrate_chunks_content
from src.db.repositories.user import UserRepository
from src.services.search import HybridSearchService
from src.services.tools.history import exec_count_messages_or_events, exec_search_chat_history
from src.utils.formatting import format_chunk_messages, format_speaker_label


def test_format_speaker_label_handles_unchanged_renamed_and_fallbacks():
    # 未改名：零额外后缀
    assert format_speaker_label("李四", "lisi", "李四", "lisi") == "李四"
    # 改名：现名 + 当时昵称
    assert format_speaker_label("张三", "zhangsan", "李四", "lisi") == "李四 (当时昵称: 张三)"
    # users 无记录（LEFT JOIN 为 NULL）：回退历史快照
    assert format_speaker_label("张三", "zhangsan", None, None) == "张三"
    # 当时昵称缺失为 Unknown 但现名已补齐：直接显示现名
    assert format_speaker_label("Unknown", None, "李四", "lisi") == "李四"
    # 全空兜底
    assert format_speaker_label(None, None, None, None) == "Unknown"
    # 兼容未配置属性的 MagicMock（非 str 安全忽略）
    mock_val = MagicMock()
    assert format_speaker_label("Alice", "alice", mock_val, mock_val) == "Alice"


def test_format_chunk_messages_localizes_truncates_and_formats_renamed_speaker():
    msgs = [
        {
            "message_id": 5001,
            "reply_to_message_id": None,
            "full_name": "张三",
            "username": "zhangsan",
            "current_full_name": "李四",
            "current_username": "lisi",
            "text": "今天吃什么？",
            "created_at": datetime(2026, 9, 18, 12, 0, 0, tzinfo=UTC),
        },
        {
            "message_id": 5002,
            "reply_to_message_id": 5001,
            "full_name": "Bob",
            "username": "bob",
            "current_full_name": "Bob",
            "current_username": "bob",
            "text": "吃火锅" + ("呀" * 30),
            "created_at": datetime(2026, 9, 18, 12, 1, 0, tzinfo=UTC),
        },
    ]

    formatted = format_chunk_messages(msgs, timezone_str="Asia/Shanghai", max_single_message_length=10)
    lines = formatted.splitlines()
    assert lines[0] == "[message_id: 5001] [2026-09-18 20:00:00] 李四 (当时昵称: 张三): 今天吃什么？"
    assert lines[1].startswith("[message_id: 5002] [reply_to: 5001] [2026-09-18 20:01:00] Bob: ")
    assert lines[1].endswith("...[已截断]")


@pytest.mark.asyncio
async def test_hydrate_chunks_content_multi_chat_timezones_and_empty_filter():
    mock_session = AsyncMock()
    msg_row_1 = SimpleNamespace(
        chunk_id=10,
        message_id=100,
        reply_to_message_id=None,
        user_id=1,
        full_name="OldAlice",
        username="alice",
        current_full_name="NewAlice",
        current_username="alice",
        text="上海群消息",
        created_at=datetime(2026, 9, 18, 12, 0, 0, tzinfo=UTC),
    )
    msg_row_2 = SimpleNamespace(
        chunk_id=20,
        message_id=200,
        reply_to_message_id=None,
        user_id=2,
        full_name="Bob",
        username="bob",
        current_full_name="Bob",
        current_username="bob",
        text="纽约群消息",
        created_at=datetime(2026, 9, 18, 12, 0, 0, tzinfo=UTC),
    )
    tz_rows = [
        SimpleNamespace(chat_id=-1001, timezone="Asia/Shanghai"),
        SimpleNamespace(chat_id=-1002, timezone="America/New_York"),
    ]
    mock_session.execute.side_effect = [
        MagicMock(fetchall=MagicMock(return_value=[msg_row_1, msg_row_2])),
        MagicMock(fetchall=MagicMock(return_value=tz_rows)),
    ]

    chunks = [
        {"id": 10, "chat_id": -1001, "start_message_id": 100, "end_message_id": 110},
        {"id": 20, "chat_id": -1002, "start_message_id": 200, "end_message_id": 210},
        {"id": 30, "chat_id": -1002, "start_message_id": 300, "end_message_id": 310},
    ]
    hydrated = await hydrate_chunks_content(mock_session, chunks)

    assert set(hydrated.keys()) == {10, 20}
    assert "[2026-09-18 20:00:00] NewAlice (当时昵称: OldAlice): 上海群消息" in hydrated[10]
    assert "[2026-09-18 08:00:00] Bob: 纽约群消息" in hydrated[20]


@pytest.mark.asyncio
async def test_user_upsert_update_current_false_preserves_latest_identity():
    repo = UserRepository()
    mock_session = AsyncMock()
    existing = User(
        user_id=101,
        current_full_name="最新昵称",
        current_username="latest_handle",
        historical_names=["最新昵称"],
        historical_usernames=["latest_handle"],
    )
    mock_session.execute.side_effect = [
        MagicMock(scalars=MagicMock(return_value=MagicMock(all=MagicMock(return_value=[existing])))),
        MagicMock(),
    ]

    await repo.upsert_users_batch(
        mock_session,
        [{"user_id": 101, "full_name": "2023旧昵称", "username": None}],
        update_current=False,
    )

    insert_stmt = mock_session.execute.call_args_list[1][0][0]
    updated_cols = [col for col, _ in insert_stmt._post_values_clause.update_values_to_set]
    assert "current_full_name" not in updated_cols
    assert "current_username" not in updated_cols
    assert "historical_names" in updated_cols
    assert "historical_usernames" in updated_cols


@pytest.mark.asyncio
async def test_history_tools_short_circuit_when_speaker_not_in_users():
    mock_session = AsyncMock()
    mock_user_repo = AsyncMock()
    mock_user_repo.resolve_user_by_name.return_value = []
    mock_msg_repo = AsyncMock()

    search_res = await exec_search_chat_history(
        session=mock_session,
        chat_id=-1001,
        start_time="2026-01-01T00:00:00+08:00",
        end_time="2026-12-31T23:59:59+08:00",
        speaker_name="根本不存在的人",
        message_repo=mock_msg_repo,
        user_repo=mock_user_repo,
    )
    assert search_res == {"entity_resolution": None, "messages": [], "has_more": False}
    mock_msg_repo.search_chat_history.assert_not_awaited()

    count_res = await exec_count_messages_or_events(
        session=mock_session,
        chat_id=-1001,
        start_time="2026-01-01T00:00:00+08:00",
        end_time="2026-12-31T23:59:59+08:00",
        keywords=["午饭"],
        speaker_name="根本不存在的人",
        message_repo=mock_msg_repo,
        user_repo=mock_user_repo,
    )
    assert count_res["matching_count"] == 0
    assert count_res["samples"] == []
    mock_msg_repo.count_messages_or_events.assert_not_awaited()


@pytest.mark.asyncio
async def test_hybrid_search_lazy_hydration_slices_before_hydrate_when_rerank_disabled():
    mock_session = AsyncMock()
    mock_chunk_repo = AsyncMock()
    t = datetime(2026, 9, 18, 10, 0, tzinfo=UTC)
    bm25_rows = [
        SimpleNamespace(
            id=i, chat_id=-1001, start_message_id=i * 10, end_message_id=i * 10 + 5,
            start_time=t, end_time=t, bm25_score=-float(10 - i),
        )
        for i in range(1, 8)
    ]
    mock_chunk_repo.bm25_search.return_value = bm25_rows
    mock_chunk_repo.hydrate_chunks.return_value = {1: "c1", 2: "c2", 3: "c3"}

    mock_embedding = AsyncMock()
    mock_embedding.is_enabled = False
    mock_embedding.is_configured = False

    svc = HybridSearchService(
        embedding_service=mock_embedding,
        chunk_repo=mock_chunk_repo,
        rerank_enabled=False,
    )
    results = await svc.retrieve_stage1(
        session=mock_session,
        chat_id=-1001,
        query="测试",
        query_vector=None,
        candidate_limit=15,
        final_limit=3,
        timezone_str="Asia/Shanghai",
    )

    assert [r["id"] for r in results] == [1, 2, 3]
    hydrated_arg = mock_chunk_repo.hydrate_chunks.call_args[0][1]
    assert [c["id"] for c in hydrated_arg] == [1, 2, 3]


@pytest.mark.asyncio
async def test_user_repo_alias_search_text_pg_bigm_and_batch_rename_dedup():
    from src.db.repositories.user import build_alias_search_text

    assert (
        build_alias_search_text("张大仙", "Daxian_TG", ["张三", "张大仙"], ["zhangsan"])
        == "daxian_tg\nzhangsan\n张三\n张大仙"
    )

    repo = UserRepository()
    mock_session = AsyncMock()
    # 1. 同批内改名：不应丢失早期昵称，且生成 alias_search_text
    mock_session.execute.side_effect = [
        MagicMock(scalars=MagicMock(return_value=MagicMock(all=MagicMock(return_value=[])))),
        MagicMock(),
    ]
    await repo.upsert_users_batch(
        mock_session,
        [
            {"user_id": 201, "full_name": "张三", "username": "zs"},
            {"user_id": 201, "full_name": "张大仙", "username": "zdx"},
        ],
    )
    insert_stmt = mock_session.execute.call_args_list[1][0][0]
    compiled_params = insert_stmt.compile().params
    assert "张三" in compiled_params["historical_names_m0"]
    assert "张大仙" in compiled_params["historical_names_m0"]
    assert compiled_params["alias_search_text_m0"] == "zdx\nzs\n张三\n张大仙"

    # 2. 稳态无变化用户直接跳过写库（零写放大）
    unchanged_user = User(
        user_id=201,
        current_full_name="张大仙",
        current_username="zdx",
        historical_names=["张三", "张大仙"],
        historical_usernames=["zs", "zdx"],
        alias_search_text="zdx\nzs\n张三\n张大仙",
    )
    mock_session_noop = AsyncMock()
    mock_session_noop.execute.return_value = MagicMock(
        scalars=MagicMock(return_value=MagicMock(all=MagicMock(return_value=[unchanged_user])))
    )
    await repo.upsert_users_batch(
        mock_session_noop,
        [{"user_id": 201, "full_name": "张大仙", "username": "zdx"}],
    )
    assert mock_session_noop.execute.await_count == 1  # 仅 SELECT，未执行写操作

    # 3. resolve_user_by_name 严格走 alias_search_text LIKE（命中 pg_bigm，不含 ILIKE / JSONB CAST）
    mock_session_query = AsyncMock()
    mock_session_query.execute.return_value = MagicMock(
        scalars=MagicMock(return_value=MagicMock(all=MagicMock(return_value=[unchanged_user])))
    )
    matched = await repo.resolve_user_by_name(mock_session_query, "@ZDX", chat_id=-1001)
    assert len(matched) == 1
    query_compiled = mock_session_query.execute.call_args[0][0].compile()
    sql_lower = str(query_compiled).lower()
    assert "users.alias_search_text like" in sql_lower
    assert "ilike" not in sql_lower
    assert "%zdx%" in query_compiled.params.values()


def test_build_json_user_summaries_picks_latest_name_and_all_aliases():
    from scripts.import_history_json import build_json_user_summaries

    raw_msgs = [
        {
            "id": 1,
            "type": "message",
            "date_unixtime": "1650000000",
            "from": "2022旧名",
            "from_id": "user555",
            "text": "old",
        },
        {
            "id": 2,
            "type": "message",
            "date_unixtime": "1770000000",
            "from": "2026新名",
            "from_id": "user555",
            "text": "new",
        },
    ]
    summaries = build_json_user_summaries(raw_msgs, chat_id=-1001)
    assert len(summaries) == 1
    assert summaries[0]["user_id"] == 555
    assert summaries[0]["full_name"] == "2026新名"
    assert summaries[0]["historical_names"] == ["2022旧名", "2026新名"]


@pytest.mark.asyncio
async def test_embedding_worker_advances_cursor_past_empty_orphan_chunks():
    from contextlib import asynccontextmanager

    from src.workers.embedding_worker import EmbeddingWorker

    class _SF:
        @asynccontextmanager
        async def __call__(self):
            yield SimpleNamespace()

        @asynccontextmanager
        async def begin(self):
            yield SimpleNamespace()

    t1 = datetime(2026, 9, 18, 12, 0, tzinfo=UTC)
    t2 = datetime(2026, 9, 18, 11, 0, tzinfo=UTC)
    orphan_batch = [
        SimpleNamespace(id=20, chat_id=-1001, start_message_id=1, end_message_id=2, end_time=t1),
        SimpleNamespace(id=19, chat_id=-1001, start_message_id=3, end_message_id=4, end_time=t1),
    ]
    valid_batch = [
        SimpleNamespace(id=10, chat_id=-1001, start_message_id=5, end_message_id=6, end_time=t2),
    ]
    chunk_repo = SimpleNamespace(
        get_unembedded_chunks=AsyncMock(side_effect=[orphan_batch, valid_batch]),
        hydrate_chunks=AsyncMock(side_effect=[{}, {10: "有效分块正文"}]),
        update_chunk_embeddings=AsyncMock(return_value=1),
    )
    embed_svc = SimpleNamespace(
        is_enabled=True,
        is_configured=True,
        model="m",
        api_base="https://api.example.com/v1",
        get_embeddings=AsyncMock(return_value=[[0.1, 0.2]]),
    )
    worker = EmbeddingWorker(
        session_factory=_SF(),
        embedding_service=embed_svc,
        chunk_repo=chunk_repo,
        batch_size=2,
        max_batches_per_tick=2,
        recent_days=None,
    )
    updated = await worker.run_once()
    assert updated == 1
    second_call_kwargs = chunk_repo.get_unembedded_chunks.call_args_list[1].kwargs
    assert second_call_kwargs["before_end_time"] == t1
    assert second_call_kwargs["before_id"] == 19
    assert worker._scan_cursor is None  # 扫到尾部后自动重置游标


@pytest.mark.asyncio
async def test_episodic_memory_short_circuits_unknown_speaker_and_clamps_limit():
    from contextlib import asynccontextmanager

    from src.services.tools.memory import exec_search_episodic_memory_uow

    class _SF:
        @asynccontextmanager
        async def __call__(self):
            yield AsyncMock()

    mock_search = AsyncMock()
    mock_search.compute_query_embedding.return_value = ([0.1], 0.01)
    mock_user_repo = AsyncMock()
    mock_user_repo.resolve_user_by_name.return_value = []

    res = await exec_search_episodic_memory_uow(
        session_factory=_SF(),
        chat_id=-1001,
        query="火锅",
        speaker_name="不存在的用户",
        limit=-5,
        search_service=mock_search,
        user_repo=mock_user_repo,
    )
    assert res == []
    mock_search.retrieve_stage1.assert_not_awaited()
    mock_search.finalize_rerank.assert_not_awaited()


@pytest.mark.asyncio
async def test_count_embedding_stats_uses_total_minus_unembedded_without_not_null_scan():
    from src.db.repositories.chunk import DialogueChunkRepository

    repo = DialogueChunkRepository()
    mock_session = AsyncMock()
    mock_session.execute.side_effect = [
        MagicMock(scalar=MagicMock(return_value=100)),  # total
        MagicMock(scalar=MagicMock(return_value=30)),   # all_unembedded
        MagicMock(scalar=MagicMock(return_value=12)),   # window_pending
    ]
    embedded, pending = await repo.count_embedding_stats(
        mock_session, cutoff_time=datetime(2026, 9, 1, tzinfo=UTC)
    )
    assert (embedded, pending) == (70, 12)
    for call in mock_session.execute.call_args_list:
        assert "is not null" not in str(call[0][0]).lower()


@pytest.mark.asyncio
async def test_hybrid_search_topup_hydration_when_first_candidate_empty():
    mock_session = AsyncMock()
    mock_chunk_repo = AsyncMock()
    t = datetime(2026, 9, 18, 10, 0, tzinfo=UTC)
    bm25_rows = [
        SimpleNamespace(
            id=i, chat_id=-1001, start_message_id=i * 10, end_message_id=i * 10 + 5,
            start_time=t, end_time=t, bm25_score=-float(10 - i),
        )
        for i in range(1, 5)
    ]
    mock_chunk_repo.bm25_search.return_value = bm25_rows
    # 第 1 批回查 {1, 2} 中 chunk 1 为空 -> 自动补查第 2 批 {3} 凑满 final_limit=2
    mock_chunk_repo.hydrate_chunks.side_effect = [{2: "c2"}, {3: "c3"}]

    svc = HybridSearchService(
        embedding_service=AsyncMock(is_enabled=False, is_configured=False),
        chunk_repo=mock_chunk_repo,
        rerank_enabled=False,
    )
    results = await svc.retrieve_stage1(
        session=mock_session,
        chat_id=-1001,
        query="测试",
        query_vector=None,
        candidate_limit=10,
        final_limit=2,
        timezone_str="Asia/Shanghai",
    )
    assert [r["id"] for r in results] == [2, 3]

