"""验证 pg_stats 按群行数估算、LATERAL 活跃探测、跨群用户隔离及超管面板展示格式。"""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.bot.handlers.admin.keyboards import _render_chat_menu_text
from src.db.repositories.chat import ChatRepository
from src.db.repositories.chat_stats import (
    fetch_table_chat_stats,
    get_fast_chat_message_counts,
    parse_pg_int_array,
    resolve_batch_chat_estimate,
)
from src.db.repositories.user import UserRepository


def test_parse_pg_int_array_preserves_null_positions():
    assert parse_pg_int_array(None) == []
    assert parse_pg_int_array("{}") == []
    assert parse_pg_int_array("{-1001234567890,42}") == [-1001234567890, 42]
    assert parse_pg_int_array('{"-1001","NULL","200"}') == [-1001, None, 200]
    assert parse_pg_int_array([-1001, None, 200]) == [-1001, None, 200]


@pytest.mark.asyncio
async def test_fetch_table_chat_stats_null_alignment_and_non_mcv_semantics():
    mock_session = AsyncMock()
    rows = [
        SimpleNamespace(
            table_name="messages",
            reltuples=100000.0,
            mcv_text="{-1001,NULL,-1002}",
            mcv_freqs=[0.6, 0.05, 0.25],
            n_distinct=5.0,
            null_frac=0.0,
        ),
        SimpleNamespace(
            table_name="dialogue_chunks",
            reltuples=5000.0,
            mcv_text="{-1001}",
            mcv_freqs=[1.0],
            n_distinct=1.0,
            null_frac=0.0,
        ),
    ]
    mock_session.execute.return_value = MagicMock(fetchall=MagicMock(return_value=rows))

    stats = await fetch_table_chat_stats(mock_session)
    # NULL 槽位跳过但不错位：-1002 对齐的是 0.25 (25000) 而非 0.05
    assert stats["messages"].mcv_counts == {-1001: 60000, -1002: 25000}
    assert stats["messages"].non_mcv_estimate == 5000
    # remaining_distinct <= 0 时返回 None（避免把新活跃群误报为 0）
    assert stats["dialogue_chunks"].mcv_counts == {-1001: 5000}
    assert stats["dialogue_chunks"].non_mcv_estimate is None

    assert resolve_batch_chat_estimate(stats["messages"], -1001, has_records=True) == 60000
    assert resolve_batch_chat_estimate(stats["messages"], -1003, has_records=True) == 5000
    assert resolve_batch_chat_estimate(stats["messages"], -1003, has_records=False) == 0
    assert resolve_batch_chat_estimate(stats["dialogue_chunks"], -1003, has_records=True) is None


@pytest.mark.asyncio
async def test_get_fast_chat_message_counts_large_mcv_hit_and_wiped_guard():
    mock_session = AsyncMock()
    stats_rows = [
        SimpleNamespace(
            table_name="messages",
            reltuples=200000.0,
            mcv_text="{-1001}",
            mcv_freqs=[0.5],
            n_distinct=2.0,
            null_frac=0.0,
        ),
        SimpleNamespace(
            table_name="dialogue_chunks",
            reltuples=20000.0,
            mcv_text="{-1001}",
            mcv_freqs=[0.5],
            n_distinct=2.0,
            null_frac=0.0,
        ),
    ]
    # 1. 大群存在记录 -> 返回估算值
    mock_session.execute.side_effect = [
        MagicMock(fetchall=MagicMock(return_value=stats_rows)),
        MagicMock(scalar=MagicMock(return_value=True)),
        MagicMock(scalar=MagicMock(return_value=True)),
    ]
    result = await get_fast_chat_message_counts(mock_session, -1001)
    assert result == {
        "message_count": 100000,
        "chunk_count": 10000,
        "message_count_estimated": True,
        "chunk_count_estimated": True,
    }

    # 2. 曾是大群但消息已清空 -> EXISTS 为 False 直接归零，不展示过期估算
    mock_session.execute.side_effect = [
        MagicMock(fetchall=MagicMock(return_value=stats_rows)),
        MagicMock(scalar=MagicMock(return_value=False)),
        MagicMock(scalar=MagicMock(return_value=False)),
    ]
    wiped = await get_fast_chat_message_counts(mock_session, -1001)
    assert wiped == {
        "message_count": 0,
        "chunk_count": 0,
        "message_count_estimated": False,
        "chunk_count_estimated": False,
    }


@pytest.mark.asyncio
async def test_get_fast_chat_message_counts_small_mcv_falls_back_to_exact():
    mock_session = AsyncMock()
    stats_rows = [
        SimpleNamespace(
            table_name="messages",
            reltuples=1000.0,
            mcv_text="{-1099}",
            mcv_freqs=[0.1],  # 仅 100 条 < 5000 阈值，应走精确 COUNT(*)
            n_distinct=5.0,
            null_frac=0.0,
        ),
        SimpleNamespace(
            table_name="dialogue_chunks",
            reltuples=-1.0,
            mcv_text=None,
            mcv_freqs=None,
            n_distinct=None,
            null_frac=None,
        ),
    ]
    mock_session.execute.side_effect = [
        MagicMock(fetchall=MagicMock(return_value=stats_rows)),
        MagicMock(scalar=MagicMock(return_value=42)),
        MagicMock(scalar=MagicMock(return_value=3)),
    ]

    result = await get_fast_chat_message_counts(mock_session, -1099)
    assert result == {
        "message_count": 42,
        "chunk_count": 3,
        "message_count_estimated": False,
        "chunk_count_estimated": False,
    }
    assert mock_session.execute.call_count == 3


@pytest.mark.asyncio
async def test_list_chats_with_activity_probes_chunks_independently():
    repo = ChatRepository()
    mock_session = AsyncMock()

    chat_a = SimpleNamespace(
        chat_id=-1001,
        title="Alpha Group",
        timezone="Asia/Shanghai",
        is_active=True,
        updated_at=datetime(2026, 12, 10, 0, 0, tzinfo=UTC),
    )
    chat_b = SimpleNamespace(
        chat_id=-1002,
        title="Fresh Unchunked Group",
        timezone="UTC",
        is_active=False,
        updated_at=datetime(2026, 12, 15, 0, 0, tzinfo=UTC),
    )
    probe_rows = [
        SimpleNamespace(
            chat_id=-1001,
            latest_message_at=datetime(2026, 12, 20, 12, 0, tzinfo=UTC),
            has_chunks=True,
        ),
        SimpleNamespace(
            chat_id=-1002,
            latest_message_at=datetime(2026, 12, 19, 12, 0, tzinfo=UTC),
            has_chunks=False,
        ),
    ]
    stats_rows = [
        SimpleNamespace(
            table_name="messages",
            reltuples=10000.0,
            mcv_text="{-1001}",
            mcv_freqs=[0.75],
            n_distinct=2.0,
            null_frac=0.0,
        ),
        SimpleNamespace(
            table_name="dialogue_chunks",
            reltuples=500.0,
            mcv_text="{-1001}",
            mcv_freqs=[0.8],
            n_distinct=2.0,
            null_frac=0.0,
        ),
    ]
    mock_session.execute.side_effect = [
        MagicMock(scalars=MagicMock(return_value=MagicMock(all=MagicMock(return_value=[chat_b, chat_a])))),
        MagicMock(fetchall=MagicMock(return_value=probe_rows)),
        MagicMock(fetchall=MagicMock(return_value=stats_rows)),
    ]

    entries = await repo.list_chats_with_activity(mock_session)
    assert [e["chat"].chat_id for e in entries] == [-1001, -1002]
    assert entries[0]["estimated_message_count"] == 7500
    assert entries[0]["estimated_chunk_count"] == 400
    # 新群有消息但尚未分块：消息数走 non_mcv (2500)，分块数因 has_chunks=False 精确归零
    assert entries[1]["estimated_message_count"] == 2500
    assert entries[1]["estimated_chunk_count"] == 0


@pytest.mark.asyncio
async def test_resolve_user_by_name_scopes_to_chat_and_escapes_wildcards():
    repo = UserRepository()
    mock_session = AsyncMock()
    mock_session.execute.return_value = MagicMock(
        scalars=MagicMock(return_value=MagicMock(all=MagicMock(return_value=[])))
    )

    await repo.resolve_user_by_name(mock_session, "%_admin", chat_id=-1001)
    stmt = mock_session.execute.call_args[0][0]
    compiled = stmt.compile()
    sql_str = str(compiled)
    assert "EXISTS" in sql_str
    assert "messages.chat_id" in sql_str
    assert any(r"\%\_admin" in str(val) for val in compiled.params.values())


def test_render_chat_menu_text_formats_estimated_and_exact_counts():
    chat = SimpleNamespace(
        chat_id=-1001,
        title="Big Group",
        timezone="Asia/Shanghai",
        ingestion_source="bot",
        is_active=True,
        bot_id=None,
        system_prompt=None,
        persona_preset_id=None,
        persona_preset=None,
        proactive_enabled=False,
        proactive_mode="all",
    )
    estimated_text = _render_chat_menu_text(
        chat,
        mem_stats={
            "message_count": 12345,
            "chunk_count": 321,
            "message_count_estimated": True,
            "chunk_count_estimated": True,
        },
    )
    assert "~12,345" in estimated_text
    assert "~321" in estimated_text

    exact_text = _render_chat_menu_text(
        chat,
        mem_stats={"message_count": 1500, "chunk_count": 6},
    )
    assert "<code>1,500</code>" in exact_text
    assert "<code>6</code>" in exact_text
