from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from scripts import backfill_chunk_search_text as backfill_mod


class _FakeSessionCtx:
    def __init__(self, session: AsyncMock):
        self._session = session

    async def __aenter__(self):
        return self._session

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        return False


@pytest.mark.asyncio
async def test_backfill_rejects_chat_id_with_rebuild_index():
    with pytest.raises(ValueError, match="不可与 --chat-id 同时使用"):
        await backfill_mod.backfill_search_text(chat_id=-1001, rebuild_index=True)


@pytest.mark.asyncio
async def test_backfill_rebuild_index_recovers_missing_index_when_zero_targets():
    mock_session = AsyncMock()
    mock_session.execute.return_value = MagicMock(scalar=MagicMock(return_value=0))

    ensure_mock = AsyncMock()
    drop_mock = AsyncMock()

    with (
        patch.object(
            backfill_mod,
            "async_session_factory",
            return_value=_FakeSessionCtx(mock_session),
        ),
        patch.object(backfill_mod, "_ensure_bm25_index_exists", ensure_mock),
        patch.object(backfill_mod, "_drop_bm25_index", drop_mock),
    ):
        stats = await backfill_mod.backfill_search_text(rebuild_index=True)

    assert stats == {"scanned": 0, "updated": 0}
    drop_mock.assert_not_awaited()
    ensure_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_backfill_dry_run_handles_empty_raw_content_and_stops_after_first_batch():
    mock_session = AsyncMock()
    row_empty = MagicMock(id=1, raw_content="")
    row_ok = MagicMock(id=2, raw_content="[message_id: 2] [2026-09-18 10:00:00] Alice: 预算表")

    mock_session.execute.side_effect = [
        MagicMock(scalar=MagicMock(return_value=5000)),
        MagicMock(fetchall=MagicMock(return_value=[row_empty, row_ok])),
    ]

    with patch.object(
        backfill_mod,
        "async_session_factory",
        return_value=_FakeSessionCtx(mock_session),
    ):
        stats = await backfill_mod.backfill_search_text(dry_run=True, batch_size=2)

    assert stats == {"scanned": 2, "updated": 2}
    mock_session.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_backfill_updates_batches_and_rebuilds_index_on_success():
    mock_session = AsyncMock()
    row1 = MagicMock(id=10, raw_content="[message_id: 1] [2026-09-18 10:00:00] Alice: 预算表")
    row2 = MagicMock(id=20, raw_content="[message_id: 2] [2026-09-18 10:01:00] Bob: Docker 吃面")

    mock_session.execute.side_effect = [
        MagicMock(scalar=MagicMock(return_value=2)),
        MagicMock(fetchall=MagicMock(return_value=[row1, row2])),
        MagicMock(),  # bulk UPDATE
        MagicMock(fetchall=MagicMock(return_value=[])),
    ]

    drop_mock = AsyncMock()
    rebuild_mock = AsyncMock()

    with (
        patch.object(
            backfill_mod,
            "async_session_factory",
            return_value=_FakeSessionCtx(mock_session),
        ),
        patch.object(backfill_mod, "_drop_bm25_index", drop_mock),
        patch.object(backfill_mod, "_vacuum_and_rebuild_bm25_index", rebuild_mock),
    ):
        stats = await backfill_mod.backfill_search_text(batch_size=10, rebuild_index=True)

    assert stats == {"scanned": 2, "updated": 2}
    drop_mock.assert_awaited_once()
    rebuild_mock.assert_awaited_once()
    mock_session.commit.assert_awaited_once()

    update_call = mock_session.execute.call_args_list[2]
    assert "unnest(CAST(:ids AS bigint[]), CAST(:texts AS text[]))" in str(update_call[0][0])
    params = update_call[0][1]
    assert params["ids"] == [10, 20]
    assert "预算" in params["texts"][0] and "预算表" in params["texts"][0]
    assert "docker" in params["texts"][1] and "吃面" in params["texts"][1]


@pytest.mark.asyncio
async def test_backfill_error_does_not_mask_original_exception_with_rebuild():
    mock_session = AsyncMock()
    row1 = MagicMock(id=10, raw_content="[message_id: 1] [2026-09-18 10:00:00] Alice: 预算表")

    mock_session.execute.side_effect = [
        MagicMock(scalar=MagicMock(return_value=1)),
        MagicMock(fetchall=MagicMock(return_value=[row1])),
        RuntimeError("connection lost"),
    ]

    drop_mock = AsyncMock()
    rebuild_mock = AsyncMock()

    with (
        patch.object(
            backfill_mod,
            "async_session_factory",
            return_value=_FakeSessionCtx(mock_session),
        ),
        patch.object(backfill_mod, "_drop_bm25_index", drop_mock),
        patch.object(backfill_mod, "_vacuum_and_rebuild_bm25_index", rebuild_mock),
        pytest.raises(RuntimeError, match="connection lost"),
    ):
        await backfill_mod.backfill_search_text(rebuild_index=True)

    drop_mock.assert_awaited_once()
    rebuild_mock.assert_not_awaited()
