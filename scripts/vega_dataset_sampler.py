"""Vega Stage 1 Postgres 百万级 `messages` 表分时间片分层抽样器。"""

import argparse
import logging
import random
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from scripts.vega_dataset_helpers import (
    DEFAULT_BUCKET_RATIOS,
    MessageRecord,
    build_sample_state,
    classify_sample_bucket,
    compute_bucket_quotas,
    format_hindsight_replies,
    is_eligible_training_row,
    row_identity,
    write_jsonl,
)
from src.bot.manager import extract_bot_id_from_token
from src.config import settings
from src.db.models import Chat, Message, User
from src.db.session import async_session_factory

logger = logging.getLogger("memoflow.vega_sampler")


def _to_record(msg: Message) -> MessageRecord:
    speaker = (msg.full_name or msg.username or "群友").strip() or "群友"
    return MessageRecord(
        id=msg.id,
        chat_id=msg.chat_id,
        message_id=msg.message_id,
        user_id=msg.user_id,
        speaker=speaker,
        text=msg.text or "",
        reply_to_message_id=msg.reply_to_message_id,
        media_type=msg.media_type or "text",
        media_meta=msg.media_meta if isinstance(msg.media_meta, dict) else {},
        created_at=msg.created_at,
        is_bot=bool(msg.is_bot),
        is_self=bool(msg.is_self),
    )


async def _fetch_bot_usernames(session: AsyncSession) -> set[str]:
    """从 chats.bot_id 与 .env Token 收集 bot_id，再走 users 主键查用户名（避免全表扫描 messages）。"""
    chat_bot_ids = (
        await session.execute(select(Chat.bot_id).where(Chat.bot_id.is_not(None)).distinct())
    ).scalars().all()
    bot_ids = {int(bid) for bid in chat_bot_ids if bid is not None}
    for token in settings.get_bot_tokens():
        parsed = extract_bot_id_from_token(token)
        if parsed is not None:
            bot_ids.add(parsed)
    if not bot_ids:
        return set()

    stmt = select(User.current_username, User.historical_usernames).where(User.user_id.in_(bot_ids))
    rows = (await session.execute(stmt)).all()
    usernames: set[str] = set()
    for cur_u, hist_u in rows:
        if cur_u:
            cleaned = str(cur_u).strip().lstrip("@").lower()
            if cleaned:
                usernames.add(cleaned)
        if isinstance(hist_u, list):
            for u in hist_u:
                if u:
                    cleaned = str(u).strip().lstrip("@").lower()
                    if cleaned:
                        usernames.add(cleaned)
    return usernames


async def _fetch_candidate_chats(
    session: AsyncSession,
    chat_ids: list[int] | None,
    active_only: bool,
) -> list[tuple[int, str]]:
    stmt = select(Chat.chat_id, Chat.title).order_by(Chat.chat_id.asc())
    if chat_ids:
        stmt = stmt.where(Chat.chat_id.in_(chat_ids))
    if active_only:
        stmt = stmt.where(Chat.is_active.is_(True))
    rows = (await session.execute(stmt)).all()
    return [(int(cid), str(title or f"Chat {cid}")) for cid, title in rows]


async def _fetch_chat_time_bounds(
    session: AsyncSession, chat_id: int
) -> tuple[datetime, datetime] | None:
    stmt = select(func.min(Message.created_at), func.max(Message.created_at)).where(
        Message.chat_id == chat_id
    )
    row = (await session.execute(stmt)).one_or_none()
    if not row or row[0] is None or row[1] is None:
        return None
    return row[0], row[1]


async def _fetch_slice_messages(
    session: AsyncSession,
    chat_id: int,
    anchor: datetime,
    limit: int,
) -> list[MessageRecord]:
    stmt = (
        select(Message)
        .where(Message.chat_id == chat_id, Message.created_at >= anchor)
        .order_by(Message.created_at.asc(), Message.message_id.asc())
        .limit(limit)
    )
    rows = (await session.execute(stmt)).scalars().all()
    return [_to_record(m) for m in rows]


async def _fetch_context_window(
    session: AsyncSession,
    chat_id: int,
    center_time: datetime,
    context_minutes: int,
    hindsight_minutes: int,
) -> list[MessageRecord]:
    start_ts = center_time - timedelta(minutes=context_minutes)
    end_ts = center_time + timedelta(minutes=hindsight_minutes)
    stmt = (
        select(Message)
        .where(
            Message.chat_id == chat_id,
            Message.created_at >= start_ts,
            Message.created_at <= end_ts,
        )
        .order_by(Message.created_at.asc(), Message.message_id.asc())
    )
    rows = (await session.execute(stmt)).scalars().all()
    return [_to_record(m) for m in rows]


async def _fetch_bot_parent_ids(
    session: AsyncSession,
    chat_id: int,
    parent_ids: set[int],
) -> set[int]:
    if not parent_ids:
        return set()
    stmt = select(Message.message_id).where(
        Message.chat_id == chat_id,
        Message.message_id.in_(list(parent_ids)),
        (Message.is_bot.is_(True) | Message.is_self.is_(True)),
    )
    rows = (await session.execute(stmt)).scalars().all()
    return {int(mid) for mid in rows}


def _collect_slice_candidates(
    slice_rows: list[MessageRecord],
    bot_usernames: set[str],
    bot_parent_ids: set[int],
    quotas: dict[str, int],
    buckets: dict[str, list[dict[str, Any]]],
    seen_keys: set[str],
    rng: random.Random,
) -> list[tuple[MessageRecord, str]]:
    """从单个时间切片内筛出尚未达标的候选消息，返回 `(record, bucket)`。"""
    ordered = list(slice_rows)
    rng.shuffle(ordered)
    picked: list[tuple[MessageRecord, str]] = []

    for row in ordered:
        key = row_identity(row.chat_id, row.message_id)
        if key in seen_keys:
            continue
        if not is_eligible_training_row(row, bot_usernames, bot_parent_ids):
            continue
        bucket = classify_sample_bucket(row.text)
        if len(buckets[bucket]) + sum(1 for _, b in picked if b == bucket) >= quotas[bucket]:
            continue
        seen_keys.add(key)
        picked.append((row, bucket))
    return picked


async def _build_candidate_item(
    session: AsyncSession,
    row: MessageRecord,
    bucket: str,
    chat_title: str,
    bot_usernames: set[str],
    args: argparse.Namespace,
) -> dict[str, Any]:
    window_rows = await _fetch_context_window(
        session, row.chat_id, row.created_at, args.context_minutes, args.hindsight_minutes
    )
    preceding = [
        w
        for w in window_rows
        if (w.created_at, w.message_id) < (row.created_at, row.message_id)
        # 上文窗口刻意保留回复 Bot 的群友跟进消息，不传 bot_parent_ids 以还原完整对话脉络
        and is_eligible_training_row(w, bot_usernames)
    ]
    if args.context_window > 0:
        preceding = preceding[-args.context_window :]
    else:
        preceding = []

    followups = [
        w
        for w in window_rows
        if (w.created_at, w.message_id) > (row.created_at, row.message_id)
        and not w.is_bot
        and not w.is_self
        and not (isinstance(w.media_meta, dict) and "forward_origin" in w.media_meta)
        and (w.text or "").strip()
    ][: args.hindsight_window]

    return {
        "chat_id": row.chat_id,
        "chat_title": chat_title,
        "message_id": row.message_id,
        "created_at": row.created_at.isoformat(),
        "speaker": row.speaker,
        "bucket": bucket,
        "state": build_sample_state(row, preceding),
        "hindsight_replies": format_hindsight_replies(followups),
    }


def _build_shuffled_chat_anchors(
    cid: int,
    title: str,
    min_dt: datetime,
    max_dt: datetime,
    slices_per_chat: int,
    rng: random.Random,
) -> list[tuple[int, str, datetime]]:
    span_sec = max(0.0, (max_dt - min_dt).total_seconds())
    denom = max(1, slices_per_chat - 1) if slices_per_chat > 1 else 1
    anchors = [
        (cid, title, min_dt + timedelta(seconds=span_sec * i / denom))
        for i in range(slices_per_chat)
    ]
    rng.shuffle(anchors)
    return anchors


def _interleave_chat_anchors(
    chat_bounds: list[tuple[int, str, datetime, datetime]],
    slices_per_chat: int,
    rng: random.Random | None = None,
) -> list[tuple[int, str, datetime]]:
    """交错生成 `(chat_id, title, anchor_dt)` 列表，先按固定种子打乱每群时间片顺序以防早停偏斜。"""
    if slices_per_chat <= 0 or not chat_bounds:
        return []
    shuffler = rng if rng is not None else random.Random(42)
    per_chat = [
        _build_shuffled_chat_anchors(cid, title, min_dt, max_dt, slices_per_chat, shuffler)
        for cid, title, min_dt, max_dt in chat_bounds
    ]
    return [anchors[idx] for idx in range(slices_per_chat) for anchors in per_chat]


async def _process_single_slice(
    session: AsyncSession,
    cid: int,
    title: str,
    anchor: datetime,
    bot_usernames: set[str],
    quotas: dict[str, int],
    buckets: dict[str, list[dict[str, Any]]],
    seen_keys: set[str],
    rng: random.Random,
    args: argparse.Namespace,
) -> None:
    slice_rows = await _fetch_slice_messages(session, cid, anchor, args.slice_limit)
    if not slice_rows:
        return
    parent_ids = {r.reply_to_message_id for r in slice_rows if r.reply_to_message_id}
    bot_parent_ids = await _fetch_bot_parent_ids(session, cid, parent_ids)
    picked = _collect_slice_candidates(
        slice_rows, bot_usernames, bot_parent_ids, quotas, buckets, seen_keys, rng
    )
    for row, bucket in picked:
        item = await _build_candidate_item(session, row, bucket, title, bot_usernames, args)
        buckets[bucket].append(item)


async def sample_candidates(args: argparse.Namespace) -> Path:
    """按 `(chat_id, created_at)` 索引时间切片分层抽样并写出 `candidates.jsonl`。"""
    out_dir = Path(args.out_dir)
    candidates_path = out_dir / "candidates.jsonl"
    quotas = compute_bucket_quotas(args.target_total, DEFAULT_BUCKET_RATIOS)
    buckets: dict[str, list[dict[str, Any]]] = {name: [] for name in quotas}
    seen_keys: set[str] = set()
    rng = random.Random(args.seed)

    async with async_session_factory() as session:
        bot_usernames = await _fetch_bot_usernames(session)
        chats = await _fetch_candidate_chats(session, args.chat_id, args.active_only)
        if not chats:
            raise SystemExit("未找到符合条件的群组记录，请检查 chats 表或 --chat-id 参数。")

        bounds: list[tuple[int, str, datetime, datetime]] = []
        for cid, title in chats:
            b = await _fetch_chat_time_bounds(session, cid)
            if b is not None:
                bounds.append((cid, title, b[0], b[1]))
        if not bounds:
            raise SystemExit("所选群组在 messages 表中没有数据。")

        anchors = _interleave_chat_anchors(bounds, args.slices_per_chat, rng=rng)
        logger.info("开始扫描 %d 个群共 %d 个时间锚点，目标分布: %s", len(bounds), len(anchors), quotas)

        for cid, title, anchor in anchors:
            if all(len(buckets[name]) >= quotas[name] for name in quotas):
                break
            await _process_single_slice(
                session, cid, title, anchor, bot_usernames, quotas, buckets, seen_keys, rng, args
            )

    all_items = [item for rows in buckets.values() for item in rows]
    all_items.sort(key=lambda x: (x["created_at"], x["chat_id"], x["message_id"]))
    write_jsonl(candidates_path, all_items)
    summary = {k: len(v) for k, v in buckets.items()}
    shortfalls = {k: quotas[k] - len(v) for k, v in buckets.items() if len(v) < quotas[k]}
    if shortfalls:
        logger.warning("部分抽样桶未填满配额 (缺口=%s)，已保留全部可用候选。", shortfalls)
    logger.info("抽样完成：总计 %d 条（分桶=%s）-> %s", len(all_items), summary, candidates_path)
    return candidates_path
