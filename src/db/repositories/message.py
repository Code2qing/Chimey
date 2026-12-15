from datetime import datetime
from typing import Any

from sqlalchemy import and_, exists, func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.models import Chat, Message
from src.db.repositories.base import BaseRepository
from src.utils.timezone import format_datetime_for_chat, parse_iso_with_chat_timezone


def _escape_like_pattern(keyword: str) -> str:
    """转义 LIKE 通配符并转小写，配合 (chat_id, lower(text) gin_bigm_ops) 复合索引加速。"""
    escaped = keyword.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


class MessageRepository(BaseRepository[Message]):
    """原始消息事实表仓储"""

    MAX_CONTEXT_LIMIT = 50

    def __init__(self):
        super().__init__(Message)

    async def bulk_insert_idempotent(
        self,
        session: AsyncSession,
        records: list[dict[str, Any]],
    ) -> None:
        """批量幂等落库（冲突时跳过）"""
        if not records:
            return
        stmt = insert(Message).values(records)
        stmt = stmt.on_conflict_do_nothing(index_elements=["chat_id", "message_id"])
        await session.execute(stmt)

    async def get_reply_tree(
        self,
        session: AsyncSession,
        chat_id: int,
        target_message_id: int,
        max_depth: int = 5,
    ) -> list[dict[str, Any]]:
        """使用递归 CTE 向上回溯消息引用链树"""
        query = text(
            """
            WITH RECURSIVE reply_tree AS (
                SELECT id, chat_id, message_id, user_id, full_name, text, media_type,
                       reply_to_message_id, created_at, is_bot, is_self, 1 AS depth
                FROM messages
                WHERE chat_id = :chat_id AND message_id = :target_message_id
                UNION ALL
                SELECT m.id, m.chat_id, m.message_id, m.user_id, m.full_name, m.text,
                       m.media_type, m.reply_to_message_id, m.created_at, m.is_bot, m.is_self, rt.depth + 1
                FROM messages m
                INNER JOIN reply_tree rt ON m.chat_id = rt.chat_id AND m.message_id = rt.reply_to_message_id
                WHERE rt.depth < :max_depth
            )
            SELECT id, chat_id, message_id, user_id, full_name, text, media_type,
                   reply_to_message_id, created_at, is_bot, is_self, depth
            FROM reply_tree
            ORDER BY depth DESC, created_at ASC;
            """
        )
        result = await session.execute(
            query,
            {
                "chat_id": chat_id,
                "target_message_id": target_message_id,
                "max_depth": max_depth,
            },
        )
        rows = result.fetchall()
        return [
            {
                "id": r.id,
                "message_id": r.message_id,
                "reply_to_message_id": r.reply_to_message_id,
                "user_id": r.user_id,
                "speaker": r.full_name,
                "text": r.text,
                "created_at": r.created_at,
                "is_bot": r.is_bot,
                "is_self": r.is_self,
            }
            for r in rows
        ]

    async def get_recent_messages(
        self,
        session: AsyncSession,
        chat_id: int,
        limit: int = 15,
    ) -> list[dict[str, Any]]:
        """拉取本群最近 N 条时间线流水消息（时序正序返回）"""
        stmt = (
            select(Message)
            .where(Message.chat_id == chat_id)
            .order_by(Message.created_at.desc(), Message.message_id.desc())
            .limit(limit)
        )
        result = await session.execute(stmt)
        messages = list(result.scalars().all())
        messages.reverse()
        return [
            {
                "id": m.id,
                "message_id": m.message_id,
                "reply_to_message_id": m.reply_to_message_id,
                "user_id": m.user_id,
                "speaker": m.full_name or m.username or "Unknown",
                "text": m.text,
                "created_at": m.created_at,
                "is_bot": m.is_bot,
                "is_self": m.is_self,
            }
            for m in messages
        ]

    async def search_chat_history(
        self,
        session: AsyncSession,
        chat_id: int,
        start_time: str,
        end_time: str,
        user_ids: list[int] | None = None,
        speaker_name: str | None = None,
        keywords: str | None = None,
        limit: int = 50,
        order: str = "asc",
        after_message_id: int | None = None,
        before_message_id: int | None = None,
        timezone_str: str = "Asia/Shanghai",
    ) -> tuple[list[dict[str, Any]], bool]:
        """按时间范围、不可变 user_id、或模糊发言人昵称检索群内原始消息"""
        try:
            st = parse_iso_with_chat_timezone(start_time, timezone_str)
            et = parse_iso_with_chat_timezone(end_time, timezone_str)
        except Exception as e:
            return [{"error": f"Invalid ISO-8601 timestamp format: {e}"}], False

        conditions = [
            Message.chat_id == chat_id,
            Message.created_at >= st,
            Message.created_at <= et,
        ]

        if after_message_id is not None:
            conditions.append(Message.message_id > after_message_id)
        if before_message_id is not None:
            conditions.append(Message.message_id < before_message_id)

        # 优先使用对齐出的不可变 user_ids，彻底穿透改名
        if user_ids:
            conditions.append(Message.user_id.in_(user_ids))
        elif speaker_name:
            conditions.append(
                or_(
                    Message.full_name.ilike(f"%{speaker_name}%"),
                    Message.username.ilike(f"%{speaker_name}%"),
                )
            )

        clean_kw = keywords.strip() if keywords else ""
        if clean_kw:
            conditions.append(func.lower(Message.text).like(_escape_like_pattern(clean_kw)))

        order_dir = order.strip().lower() if isinstance(order, str) else "asc"
        order_clauses = (
            (Message.created_at.desc(), Message.message_id.desc())
            if order_dir == "desc"
            else (Message.created_at.asc(), Message.message_id.asc())
        )

        actual_limit = min(max(1, limit), 300)

        stmt = (
            select(
                Message.message_id,
                Message.full_name,
                Message.username,
                Message.text,
                Message.created_at,
                Message.reply_to_message_id,
            )
            .where(and_(*conditions))
            .order_by(*order_clauses)
            .limit(actual_limit + 1)
        )
        result = await session.execute(stmt)
        rows = result.fetchall()

        has_more = len(rows) > actual_limit
        if has_more:
            rows = rows[:actual_limit]

        messages = [
            {
                "message_id": r.message_id,
                "speaker": r.full_name or r.username or "Unknown",
                "text": r.text,
                "time": format_datetime_for_chat(r.created_at, timezone_str),
                "reply_to_message_id": r.reply_to_message_id,
            }
            for r in rows
        ]
        return messages, has_more

    async def count_messages_or_events(
        self,
        session: AsyncSession,
        chat_id: int,
        start_time: str,
        end_time: str,
        keywords: list[str],
        user_ids: list[int] | None = None,
        speaker_name: str | None = None,
        timezone_str: str = "Asia/Shanghai",
    ) -> dict[str, Any]:
        """统计时间段内的关键词匹配频次并抽取样本（支持不可变 user_id 穿透改名）"""
        try:
            st = parse_iso_with_chat_timezone(start_time, timezone_str)
            et = parse_iso_with_chat_timezone(end_time, timezone_str)
        except Exception as e:
            return {"error": f"Invalid ISO-8601 timestamp format: {e}"}

        base_conditions = [
            Message.chat_id == chat_id,
            Message.created_at >= st,
            Message.created_at <= et,
        ]

        if user_ids:
            base_conditions.append(Message.user_id.in_(user_ids))
        elif speaker_name:
            base_conditions.append(
                or_(
                    Message.full_name.ilike(f"%{speaker_name}%"),
                    Message.username.ilike(f"%{speaker_name}%"),
                )
            )

        clean_keywords = [kw.strip() for kw in keywords if kw and kw.strip()]
        if keywords and not clean_keywords:
            return {
                "matching_count": 0,
                "keywords": keywords,
                "samples": [],
                "note": "请仔细核查 samples 列表中的真实语境，区分'口头谈论'与'实际动作发生'。",
            }

        kw_conditions = [
            func.lower(Message.text).like(_escape_like_pattern(kw)) for kw in clean_keywords
        ]
        if kw_conditions:
            base_conditions.append(or_(*kw_conditions))

        # 1. 统计命中总数
        count_stmt = select(func.count()).select_from(Message).where(and_(*base_conditions))
        total_count = (await session.execute(count_stmt)).scalar() or 0

        # 2. 抽样供动作校验
        sample_stmt = (
            select(
                Message.message_id,
                Message.full_name,
                Message.username,
                Message.text,
                Message.created_at,
            )
            .where(and_(*base_conditions))
            .order_by(Message.created_at.asc())
            .limit(15)
        )
        sample_res = await session.execute(sample_stmt)
        samples = [
            {
                "message_id": r.message_id,
                "speaker": r.full_name or r.username,
                "text": r.text,
                "time": format_datetime_for_chat(r.created_at, timezone_str),
            }
            for r in sample_res.fetchall()
        ]

        return {
            "matching_count": total_count,
            "keywords": keywords,
            "samples": samples,
            "note": "请仔细核查 samples 列表中的真实语境，区分'口头谈论'与'实际动作发生'。",
        }

    async def is_message_from_self(
        self,
        session: AsyncSession,
        chat_id: int,
        message_id: int,
    ) -> bool:
        """检查特定消息是否由机器人自身发出 (is_self=True)"""
        stmt = select(Message.is_self).where(
            Message.chat_id == chat_id,
            Message.message_id == message_id,
        )
        res = await session.execute(stmt)
        val = res.scalar_one_or_none()
        return bool(val)

    async def get_unchunked_chat_ids(
        self,
        session: AsyncSession,
        start_time: datetime | None = None,
    ) -> list[int]:
        """查询所有存在未分块消息的 chat_id（由 chats 驱动 EXISTS，避免大表全量去重扫描）。"""
        exists_conditions = [Message.chat_id == Chat.chat_id, Message.chunked.is_(False)]
        if start_time is not None:
            exists_conditions.append(Message.created_at >= start_time)
        stmt = select(Chat.chat_id).where(exists().where(*exists_conditions))
        res = await session.execute(stmt)
        return [row[0] for row in res.fetchall()]

    async def get_unchunked_stats(
        self,
        session: AsyncSession,
        chat_id: int,
        start_time: datetime | None = None,
        max_count: int | None = None,
    ) -> tuple[int, datetime | None]:
        """获取某群未分块消息数量与最新消息时间；指定 max_count 时仅倒序扫描前 N 条索引。"""
        conditions = [Message.chat_id == chat_id, Message.chunked.is_(False)]
        if start_time is not None:
            conditions.append(Message.created_at >= start_time)

        if max_count is not None and max_count > 0:
            subq = (
                select(Message.created_at.label("created_at"))
                .where(*conditions)
                .order_by(Message.created_at.desc())
                .limit(max_count)
                .subquery()
            )
            stmt = select(func.count(), func.max(subq.c.created_at))
        else:
            stmt = select(func.count(Message.id), func.max(Message.created_at)).where(*conditions)
        res = await session.execute(stmt)
        return res.fetchone() or (0, None)

    async def get_unchunked_batch(
        self,
        session: AsyncSession,
        chat_id: int,
        limit: int = 30,
        start_time: datetime | None = None,
    ) -> list[Message]:
        """获取某群未分块消息批次（可指定起始时间过滤）"""
        conditions = [Message.chat_id == chat_id, Message.chunked.is_(False)]
        if start_time is not None:
            conditions.append(Message.created_at >= start_time)

        stmt = select(Message).where(*conditions).order_by(Message.created_at.asc()).limit(limit)
        res = await session.execute(stmt)
        return list(res.scalars().all())

    async def mark_messages_chunked(self, session: AsyncSession, message_db_ids: list[int]) -> None:
        """批量标记消息已被分块处理"""
        if not message_db_ids:
            return
        stmt = update(Message).where(Message.id.in_(message_db_ids)).values(chunked=True)
        await session.execute(stmt)

    @staticmethod
    def _format_context_message(
        m: Message, timezone_str: str, is_target: bool = False
    ) -> dict[str, Any]:
        """格式化单条上下文消息字典"""
        return {
            "message_id": m.message_id,
            "speaker": m.full_name or m.username or "Unknown",
            "text": m.text,
            "time": format_datetime_for_chat(m.created_at, timezone_str),
            "reply_to_message_id": m.reply_to_message_id,
            "is_target": is_target,
        }

    async def _fetch_messages_before(
        self, session: AsyncSession, chat_id: int, message_id: int, limit: int
    ) -> list[Message]:
        """拉取指定 message_id 之前的历史消息（按时序正序返回）"""
        if limit <= 0:
            return []
        stmt = (
            select(Message)
            .where(Message.chat_id == chat_id, Message.message_id < message_id)
            .order_by(Message.message_id.desc())
            .limit(limit)
        )
        res = await session.execute(stmt)
        messages = list(res.scalars().all())
        messages.reverse()
        return messages

    async def _fetch_messages_after(
        self, session: AsyncSession, chat_id: int, message_id: int, limit: int
    ) -> list[Message]:
        """拉取指定 message_id 之后的后续消息（按时序正序返回）"""
        if limit <= 0:
            return []
        stmt = (
            select(Message)
            .where(Message.chat_id == chat_id, Message.message_id > message_id)
            .order_by(Message.message_id.asc())
            .limit(limit)
        )
        res = await session.execute(stmt)
        return list(res.scalars().all())

    async def get_message_context(
        self,
        session: AsyncSession,
        chat_id: int,
        message_id: int,
        before_limit: int = 5,
        after_limit: int = 5,
        timezone_str: str = "Asia/Shanghai",
    ) -> dict[str, Any]:
        """获取指定 message_id 自身及其前后指定数量的消息上下文"""
        actual_before = min(max(0, before_limit), self.MAX_CONTEXT_LIMIT)
        actual_after = min(max(0, after_limit), self.MAX_CONTEXT_LIMIT)

        stmt_target = select(Message).where(
            Message.chat_id == chat_id, Message.message_id == message_id
        )
        target = (await session.execute(stmt_target)).scalar_one_or_none()
        if not target:
            return {
                "error": f"Message {message_id} not found in this chat.",
                "target_message_id": message_id,
                "target_message": None,
                "messages": [],
                "before_count": 0,
                "after_count": 0,
            }

        before_msgs = await self._fetch_messages_before(session, chat_id, message_id, actual_before)
        after_msgs = await self._fetch_messages_after(session, chat_id, message_id, actual_after)

        all_msgs = [
            *[self._format_context_message(m, timezone_str, False) for m in before_msgs],
            self._format_context_message(target, timezone_str, True),
            *[self._format_context_message(m, timezone_str, False) for m in after_msgs],
        ]
        return {
            "target_message_id": message_id,
            "target_message": self._format_context_message(target, timezone_str, True),
            "messages": all_msgs,
            "before_count": len(before_msgs),
            "after_count": len(after_msgs),
        }

    async def get_surrounding_messages(
        self,
        session: AsyncSession,
        chat_id: int,
        target_message_id: int,
        before_limit: int = 5,
        after_limit: int = 5,
    ) -> list[dict[str, Any]]:
        """获取指定 message_id 自身及其前后指定数量的原始消息字典（用于工作记忆补全）。"""
        stmt_target = select(Message).where(
            Message.chat_id == chat_id, Message.message_id == target_message_id
        )
        target = (await session.execute(stmt_target)).scalar_one_or_none()

        actual_before = min(max(0, before_limit), self.MAX_CONTEXT_LIMIT)
        actual_after = min(max(0, after_limit), self.MAX_CONTEXT_LIMIT)
        before_msgs = await self._fetch_messages_before(
            session, chat_id, target_message_id, actual_before
        )
        after_msgs = await self._fetch_messages_after(
            session, chat_id, target_message_id, actual_after
        )

        ordered = [*before_msgs, *([target] if target is not None else []), *after_msgs]
        return [
            {
                "id": m.id,
                "message_id": m.message_id,
                "reply_to_message_id": m.reply_to_message_id,
                "user_id": m.user_id,
                "speaker": m.full_name or m.username or "Unknown",
                "text": m.text,
                "created_at": m.created_at,
                "is_bot": m.is_bot,
                "is_self": m.is_self,
            }
            for m in ordered
        ]
