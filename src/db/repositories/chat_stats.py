"""基于 PostgreSQL 系统统计视图的按群行数估算与索引探测工具。

设计要点：
- `pg_class.reltuples` + `pg_stats` (`most_common_vals` / `most_common_freqs`) 可在 <2ms 内
  批量估算大群的消息数与分块数，彻底避免百万级表的 `COUNT(*)` 全索引/全表扫描；
- `LATERAL` 子查询分别利用 `(chat_id, created_at, message_id)` 与 `(chat_id, start_time, end_time)`
  复合索引做单点探测，毫秒级获取各群最新消息时间与是否存在长期分块。
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, bindparam, exists, func, select, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.models import DialogueChunk, Message

_TARGET_TABLES = ("messages", "dialogue_chunks")

# 仅当 MCV 估算值达到该阈值时才走快速估算；小群走 COUNT(*) 毫秒级且 100% 精确
FAST_ESTIMATE_THRESHOLD = 5000

_PG_STATS_SQL = text(
    """
    SELECT
        c.relname AS table_name,
        c.reltuples AS reltuples,
        s.most_common_vals::text AS mcv_text,
        s.most_common_freqs AS mcv_freqs,
        s.n_distinct AS n_distinct,
        s.null_frac AS null_frac
    FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    LEFT JOIN pg_stats s
        ON s.schemaname = n.nspname
       AND s.tablename = c.relname
       AND s.attname = 'chat_id'
    WHERE n.nspname = current_schema()
      AND c.relname IN ('messages', 'dialogue_chunks')
    """
)

_CHAT_ACTIVITY_LATERAL_SQL = text(
    """
    SELECT
        cid.chat_id,
        latest_msg.created_at AS latest_message_at,
        (latest_chunk.chat_id IS NOT NULL) AS has_chunks
    FROM unnest(:chat_ids) AS cid(chat_id)
    LEFT JOIN LATERAL (
        SELECT m.created_at
        FROM messages m
        WHERE m.chat_id = cid.chat_id
        ORDER BY m.created_at DESC
        LIMIT 1
    ) latest_msg ON TRUE
    LEFT JOIN LATERAL (
        SELECT dc.chat_id
        FROM dialogue_chunks dc
        WHERE dc.chat_id = cid.chat_id
        ORDER BY dc.start_time DESC
        LIMIT 1
    ) latest_chunk ON TRUE
    """
).bindparams(bindparam("chat_ids", type_=ARRAY(BigInteger)))


@dataclass(frozen=True, slots=True)
class TableChatStats:
    """单张表按 chat_id 维度的 PostgreSQL 统计快照。"""

    reltuples: float
    mcv_counts: dict[int, int]
    non_mcv_estimate: int | None


@dataclass(frozen=True, slots=True)
class ChatActivityProbe:
    """单个群组的索引探测结果（最新消息时间与是否存在分块）。"""

    latest_message_at: datetime | None
    has_chunks: bool


def parse_pg_int_array(raw: Any) -> list[int | None]:
    """解析 PostgreSQL `most_common_vals::text`（如 '{-1001,NULL,200}'）为等长列表（保留 None 占位防错位）。"""
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        return [None if item is None else int(item) for item in raw]
    text_val = str(raw).strip()
    if len(text_val) < 2 or not (text_val.startswith("{") and text_val.endswith("}")):
        return []
    inner = text_val[1:-1].strip()
    if not inner:
        return []
    result: list[int | None] = []
    for token in inner.split(","):
        cleaned = token.strip().strip('"')
        if not cleaned or cleaned.upper() == "NULL":
            result.append(None)
        else:
            result.append(int(cleaned))
    return result


def _compute_non_mcv_estimate(
    reltuples: float,
    mcv_freqs: list[float],
    n_distinct: float | None,
    null_frac: float | None,
) -> int | None:
    """按 PostgreSQL 查询规划器公式计算非 MCV 群组的平均估算行数；统计不足/过时返回 None。"""
    if reltuples <= 0 or n_distinct is None or n_distinct == 0:
        return None
    total_distinct = (
        float(n_distinct) if n_distinct > 0 else max(1.0, abs(float(n_distinct)) * reltuples)
    )
    remaining_distinct = total_distinct - len(mcv_freqs)
    if remaining_distinct <= 0:
        return None
    remaining_frac = max(0.0, 1.0 - float(null_frac or 0.0) - sum(mcv_freqs))
    estimate = round(reltuples * remaining_frac / remaining_distinct)
    return estimate if estimate > 0 else None


def _build_table_stats(row: Any) -> TableChatStats:
    """将单行 pg_class + pg_stats 查询结果组装为 TableChatStats。"""
    reltuples = float(row.reltuples) if row.reltuples is not None else -1.0
    if reltuples <= 0:
        return TableChatStats(reltuples=reltuples, mcv_counts={}, non_mcv_estimate=None)

    mcv_vals = parse_pg_int_array(row.mcv_text)
    mcv_freqs = [float(f) for f in (row.mcv_freqs or [])]
    mcv_counts = {
        chat_id: max(0, round(reltuples * freq))
        for chat_id, freq in zip(mcv_vals, mcv_freqs, strict=False)
        if chat_id is not None
    }
    non_mcv = _compute_non_mcv_estimate(reltuples, mcv_freqs, row.n_distinct, row.null_frac)
    return TableChatStats(reltuples=reltuples, mcv_counts=mcv_counts, non_mcv_estimate=non_mcv)


async def fetch_table_chat_stats(session: AsyncSession) -> dict[str, TableChatStats]:
    """一次目录视图查询获取 messages 与 dialogue_chunks 的按群统计快照。"""
    res = await session.execute(_PG_STATS_SQL)
    stats: dict[str, TableChatStats] = {}
    for row in res.fetchall():
        table_name = str(row.table_name)
        if table_name in _TARGET_TABLES:
            stats[table_name] = _build_table_stats(row)
    return stats


async def fetch_chat_activity_probes(
    session: AsyncSession,
    chat_ids: list[int],
) -> dict[int, ChatActivityProbe]:
    """利用复合索引毫秒级批量探测各群最新消息时间与是否存在分块。"""
    if not chat_ids:
        return {}
    res = await session.execute(_CHAT_ACTIVITY_LATERAL_SQL, {"chat_ids": chat_ids})
    return {
        int(row.chat_id): ChatActivityProbe(
            latest_message_at=row.latest_message_at,
            has_chunks=bool(getattr(row, "has_chunks", False)),
        )
        for row in res.fetchall()
    }


def resolve_batch_chat_estimate(
    table_stats: TableChatStats | None,
    chat_id: int,
    *,
    has_records: bool,
) -> int | None:
    """在零表扫描模式下解析单个群在指定表中的估算行数。"""
    if not has_records:
        return 0
    if table_stats is None or table_stats.reltuples <= 0:
        return None
    if chat_id in table_stats.mcv_counts:
        return table_stats.mcv_counts[chat_id]
    return table_stats.non_mcv_estimate


async def _resolve_single_table_count(
    session: AsyncSession,
    model_cls: type[Message] | type[DialogueChunk],
    chat_id: int,
    table_stats: TableChatStats | None,
    *,
    estimate_threshold: int,
) -> tuple[int, bool]:
    """单表快速统计：大群（估算值 >= 阈值且表中非空）走 pg_stats 估算，小群/已清空群走精确 COUNT(*)。"""
    estimated = table_stats.mcv_counts.get(chat_id) if table_stats else None
    if estimated is not None and estimated >= estimate_threshold:
        has_any_stmt = select(exists(select(1).where(model_cls.chat_id == chat_id)))
        has_any = bool((await session.execute(has_any_stmt)).scalar())
        if not has_any:
            return 0, False
        return estimated, True

    count_stmt = select(func.count()).select_from(model_cls).where(model_cls.chat_id == chat_id)
    exact_count = int((await session.execute(count_stmt)).scalar() or 0)
    return exact_count, False


async def get_fast_chat_message_counts(
    session: AsyncSession,
    chat_id: int,
    *,
    estimate_threshold: int = FAST_ESTIMATE_THRESHOLD,
) -> dict[str, Any]:
    """单群快速统计：大群（>= 阈值）走 pg_stats 毫秒级估算，小群或未 ANALYZE 回退精确 COUNT(*)。"""
    stats_map = await fetch_table_chat_stats(session)
    msg_count, msg_estimated = await _resolve_single_table_count(
        session, Message, chat_id, stats_map.get("messages"), estimate_threshold=estimate_threshold
    )
    chunk_count, chunk_estimated = await _resolve_single_table_count(
        session,
        DialogueChunk,
        chat_id,
        stats_map.get("dialogue_chunks"),
        estimate_threshold=estimate_threshold,
    )
    return {
        "message_count": msg_count,
        "chunk_count": chunk_count,
        "message_count_estimated": msg_estimated,
        "chunk_count_estimated": chunk_estimated,
    }
