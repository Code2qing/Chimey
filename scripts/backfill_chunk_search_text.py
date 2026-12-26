"""dialogue_chunks.search_text 本地 jieba 分词回填脚本

用于按分块消息边界从 messages + users 批量回查原始消息，
重新生成基于 jieba 搜索模式的空格分词文本写入 dialogue_chunks.search_text 列，
供 pg_textsearch (simple) BM25 索引使用。

使用方式：
    1. 常规增量回填（仅处理 search_text 为空的分块）：
       uv run python scripts/backfill_chunk_search_text.py
    2. 生产大库推荐（30 万+ 分块，多进程并行分词 + 先删后并行重建 BM25 索引）：
       uv run python scripts/backfill_chunk_search_text.py --rebuild-index --workers 4
    3. 强制全量重算（修改分词/停用词/单条截断策略后使用）：
       uv run python scripts/backfill_chunk_search_text.py --force --rebuild-index --workers 4
    4. 演练预览前几条效果（只读首批样本，不写库）：
       uv run python scripts/backfill_chunk_search_text.py --dry-run
"""

import argparse
import asyncio
import logging
import signal
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import func, select, text  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession  # noqa: E402

from src.db.models import DialogueChunk  # noqa: E402
from src.db.repositories.chunk_hydration import fetch_messages_for_chunks  # noqa: E402
from src.db.search_constants import BM25_CHUNKS_INDEX_NAME, BM25_TEXT_CONFIG  # noqa: E402
from src.db.session import async_session_factory, close_db_engine, engine  # noqa: E402
from src.services.global_config import get_global_config, global_config_store  # noqa: E402
from src.utils.tokenizer import tokenize_messages_for_search  # noqa: E402

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(line_buffering=True)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("chimey.backfill_search_text")

_shutdown_requested = False

_REBUILD_INDEX_SQL = (
    f"CREATE INDEX IF NOT EXISTS {BM25_CHUNKS_INDEX_NAME} "
    f"ON dialogue_chunks USING bm25 (search_text) "
    f"WITH (text_config = '{BM25_TEXT_CONFIG}');"
)


def _handle_signal(signum: int, _frame: object) -> None:
    global _shutdown_requested
    if not _shutdown_requested:
        _shutdown_requested = True
        print("\n⚠️ 收到退出信号，将在当前批次提交后安全退出...")
    else:
        sys.exit(1)


async def _drop_bm25_index() -> None:
    async with engine.begin() as conn:
        await conn.execute(text(f"DROP INDEX IF EXISTS {BM25_CHUNKS_INDEX_NAME};"))
    print(f"🧹 已暂时删除 {BM25_CHUNKS_INDEX_NAME}，准备高速批量回填...")


async def _ensure_bm25_index_exists() -> None:
    """确保 BM25 索引存在（供 --rebuild-index 重试恢复缺失索引使用）。"""
    t0 = time.perf_counter()
    async with engine.begin() as conn:
        await conn.execute(text(_REBUILD_INDEX_SQL))
    print(f"✅ 已确认 {BM25_CHUNKS_INDEX_NAME} 索引就绪，耗时 {time.perf_counter() - t0:.2f}s")


async def _vacuum_and_rebuild_bm25_index() -> None:
    print("\n🔧 正在执行 VACUUM ANALYZE dialogue_chunks...")
    async with engine.connect() as conn:
        autocommit_conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
        await autocommit_conn.execute(text("VACUUM ANALYZE dialogue_chunks;"))

    print(f"🏗️ 正在并行重建 {BM25_CHUNKS_INDEX_NAME} (text_config='{BM25_TEXT_CONFIG}')...")
    await _ensure_bm25_index_exists()


async def _count_targets(session: AsyncSession, chat_id: int | None, force: bool) -> int:
    stmt = select(func.count(DialogueChunk.id))
    if chat_id is not None:
        stmt = stmt.where(DialogueChunk.chat_id == chat_id)
    if not force:
        stmt = stmt.where(DialogueChunk.search_text == "")
    return (await session.execute(stmt)).scalar() or 0


async def _fetch_batch(
    session: AsyncSession,
    last_id: int,
    batch_size: int,
    chat_id: int | None,
    force: bool,
) -> list[dict[str, int]]:
    stmt = (
        select(
            DialogueChunk.id,
            DialogueChunk.chat_id,
            DialogueChunk.start_message_id,
            DialogueChunk.end_message_id,
        )
        .where(DialogueChunk.id > last_id)
        .order_by(DialogueChunk.id.asc())
        .limit(batch_size)
    )
    if chat_id is not None:
        stmt = stmt.where(DialogueChunk.chat_id == chat_id)
    if not force:
        stmt = stmt.where(DialogueChunk.search_text == "")
    rows = (await session.execute(stmt)).fetchall()
    return [
        {
            "id": int(row.id),
            "chat_id": int(row.chat_id),
            "start_message_id": int(row.start_message_id),
            "end_message_id": int(row.end_message_id),
        }
        for row in rows
    ]


async def _bulk_update_search_text(
    session: AsyncSession, ids: list[int], texts: list[str]
) -> None:
    stmt = text(
        """
        UPDATE dialogue_chunks AS d
        SET search_text = v.search_text
        FROM unnest(CAST(:ids AS bigint[]), CAST(:texts AS text[])) AS v(id, search_text)
        WHERE d.id = v.id
        """
    )
    await session.execute(stmt, {"ids": ids, "texts": texts})


def _tokenize_worker_item(item: tuple[list[dict[str, Any]], int]) -> str:
    messages, max_message_length = item
    return tokenize_messages_for_search(messages, max_message_length=max_message_length)


def _tokenize_batch(
    chunk_messages: list[list[dict[str, Any]]],
    max_message_length: int,
    executor: ProcessPoolExecutor | None,
) -> list[str]:
    if executor is None:
        return [
            tokenize_messages_for_search(msgs, max_message_length=max_message_length)
            for msgs in chunk_messages
        ]
    tasks = [(msgs, max_message_length) for msgs in chunk_messages]
    chunksize = max(1, len(tasks) // max(1, executor._max_workers * 4))
    return list(executor.map(_tokenize_worker_item, tasks, chunksize=chunksize))


def _print_dry_run_samples(
    batch: list[dict[str, int]],
    chunk_messages: list[list[dict[str, Any]]],
    tokenized: list[str],
) -> None:
    for chunk_meta, msgs, tokens in list(zip(batch, chunk_messages, tokenized, strict=False))[:3]:
        first_preview = (
            f"{msgs[0].get('full_name') or msgs[0].get('username') or ''}: {msgs[0].get('text') or ''}"[:120]
            if msgs
            else "(无对应原始消息)"
        )
        print(f"\n--- [Dry Run 样例] Chunk ID: {chunk_meta['id']} ({len(msgs)} msgs) ---")
        print("SAMPLE:", first_preview)
        print("TOKENS:", tokens[:160])
    print("----------------------------------------")


def _print_manual_recovery_hint() -> None:
    print(
        f"\n⚠️ 注意：{BM25_CHUNKS_INDEX_NAME} 尚未重建！排查问题后请重新运行 "
        "`scripts/backfill_chunk_search_text.py --rebuild-index`，或手动执行：\n"
        f"  {_REBUILD_INDEX_SQL}"
    )


async def backfill_search_text(
    *,
    chat_id: int | None = None,
    batch_size: int = 1000,
    workers: int = 1,
    dry_run: bool = False,
    force: bool = False,
    rebuild_index: bool = False,
) -> dict[str, int]:
    """按分块消息区间回查 messages + users 并批量重算 dialogue_chunks.search_text。"""
    global _shutdown_requested
    _shutdown_requested = False

    if rebuild_index and chat_id is not None:
        raise ValueError(
            "--rebuild-index 会删除并重建整张 dialogue_chunks 表的 BM25 索引，不可与 --chat-id 同时使用"
        )

    t_start = time.perf_counter()
    stats = {"scanned": 0, "updated": 0}
    index_dropped = False

    async with async_session_factory() as session:
        total = await _count_targets(session, chat_id, force)

    print(
        f"🚀 开始回填 dialogue_chunks.search_text | 待处理: {total} | "
        f"batch={batch_size} | workers={workers} | force={force} | rebuild_index={rebuild_index}"
        f"{' [DRY RUN]' if dry_run else ''}"
    )
    if total == 0:
        if rebuild_index and not dry_run:
            await _ensure_bm25_index_exists()
        print("✅ 无需回填。")
        return stats

    if rebuild_index and not dry_run:
        await _drop_bm25_index()
        index_dropped = True

    max_msg_len = get_global_config().chunker_single_message_max_length
    executor = ProcessPoolExecutor(max_workers=workers) if workers > 1 and not dry_run else None
    last_id = 0
    try:
        while not _shutdown_requested:
            async with async_session_factory() as session:
                batch = await _fetch_batch(session, last_id, batch_size, chat_id, force)
                if not batch:
                    break

                last_id = batch[-1]["id"]
                ids = [item["id"] for item in batch]
                messages_map = await fetch_messages_for_chunks(
                    session, batch, include_users=False
                )
                chunk_messages = [messages_map.get(cid, []) for cid in ids]
                tokenized = _tokenize_batch(chunk_messages, max_msg_len, executor)
                stats["scanned"] += len(batch)

                if dry_run:
                    _print_dry_run_samples(batch, chunk_messages, tokenized)
                    break

                await _bulk_update_search_text(session, ids, tokenized)
                await session.commit()
                stats["updated"] += len(batch)

                elapsed = max(time.perf_counter() - t_start, 1e-6)
                rate = stats["scanned"] / elapsed
                pct = min(stats["scanned"] / total * 100.0, 100.0)
                print(
                    f"\r⏳ 进度: {stats['scanned']}/{total} ({pct:.1f}%) | "
                    f"速率: {rate:.0f} chunks/s",
                    end="",
                )
        if not dry_run:
            print()
    except BaseException:
        if index_dropped:
            _print_manual_recovery_hint()
        raise
    finally:
        if executor is not None:
            executor.shutdown(wait=True, cancel_futures=True)

    if index_dropped:
        if _shutdown_requested:
            _print_manual_recovery_hint()
        else:
            await _vacuum_and_rebuild_bm25_index()

    mode_tag = " [DRY RUN 仅预览首批，未写入]" if dry_run else ""
    print(
        f"🎉 回填完成{mode_tag}！共处理 {stats['updated']} 条分块，总耗时 {time.perf_counter() - t_start:.2f}s"
    )
    return stats


def main() -> None:
    parser = argparse.ArgumentParser(
        description="按分块消息边界回查 messages 并用本地 jieba 回填 dialogue_chunks.search_text 列"
    )
    parser.add_argument("--chat-id", type=int, default=None, help="仅回填指定群组 ID")
    parser.add_argument("--batch-size", type=int, default=1000, help="每批更新条数（默认 1000）")
    parser.add_argument(
        "--workers",
        type=int,
        default=1,
        help="并行分词进程数（默认 1；30 万级分块建议 2~4 以加速回填）",
    )
    parser.add_argument("--dry-run", action="store_true", help="仅预览首批样例，不写库")
    parser.add_argument("--force", action="store_true", help="强制全量重算已有 search_text 的分块")
    parser.add_argument(
        "--rebuild-index",
        action="store_true",
        help="先删 BM25 索引、批量回填、VACUUM ANALYZE 后再单次并行重建索引（推荐百万级库使用，不可与 --chat-id 同用）",
    )
    args = parser.parse_args()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    async def _runner() -> None:
        try:
            await global_config_store.load(async_session_factory)
            await backfill_search_text(
                chat_id=args.chat_id,
                batch_size=max(1, args.batch_size),
                workers=max(1, args.workers),
                dry_run=args.dry_run,
                force=args.force,
                rebuild_index=args.rebuild_index,
            )
        finally:
            await close_db_engine()

    asyncio.run(_runner())


if __name__ == "__main__":
    main()
