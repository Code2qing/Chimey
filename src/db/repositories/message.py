from typing import Any

from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.models import Message, User
from src.db.repositories.base import BaseRepository
from src.db.repositories.message_chunking import MessageChunkingMixin
from src.utils.formatting import format_speaker_label
from src.utils.timezone import format_datetime_for_chat, parse_iso_with_chat_timezone

_COUNT_NOTE = "请仔细核查 samples 列表中的真实语境，区分'口头谈论'与'实际动作发生'。"


def _escape_like_pattern(keyword: str) -> str:
    """转义 LIKE 通配符并转小写，配合 (chat_id, lower(text) gin_bigm_ops) 复合索引加速。"""
    escaped = keyword.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _build_working_memory_row(
    m: Message,
    current_full_name: str | None = None,
    current_username: str | None = None,
) -> dict[str, Any]:
    """将 ORM Message 与 users 现名信息统一组装为工作记忆字典。"""
    return {
        "id": m.id,
        "message_id": m.message_id,
        "reply_to_message_id": m.reply_to_message_id,
        "user_id": m.user_id,
        "speaker": format_speaker_label(
            m.full_name, m.username, current_full_name, current_username
        ),
        "text": m.text,
        "created_at": m.created_at,
        "is_bot": m.is_bot,
        "is_self": m.is_self,
    }


def _select_message_with_user():
    """构造带 users 现名左连接的 Message 查询基句。"""
    return select(
        Message,
        User.current_full_name,
        User.current_username,
    ).outerjoin(User, Message.user_id == User.user_id)


class MessageRepository(BaseRepository[Message], MessageChunkingMixin):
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
        """使用递归 CTE 向上回溯消息引用链树（左连 users 补齐现名）"""
        query = text(
            """
            WITH RECURSIVE reply_tree AS (
                SELECT id, chat_id, message_id, user_id, full_name, username, text, media_type,
                       reply_to_message_id, created_at, is_bot, is_self, 1 AS depth
                FROM messages
                WHERE chat_id = :chat_id AND message_id = :target_message_id
                UNION ALL
                SELECT m.id, m.chat_id, m.message_id, m.user_id, m.full_name, m.username, m.text,
                       m.media_type, m.reply_to_message_id, m.created_at, m.is_bot, m.is_self, rt.depth + 1
                FROM messages m
                INNER JOIN reply_tree rt ON m.chat_id = rt.chat_id AND m.message_id = rt.reply_to_message_id
                WHERE rt.depth < :max_depth
            )
            SELECT rt.id, rt.chat_id, rt.message_id, rt.user_id, rt.full_name, rt.username,
                   u.current_full_name, u.current_username,
                   rt.text, rt.media_type, rt.reply_to_message_id, rt.created_at, rt.is_bot, rt.is_self, rt.depth
            FROM reply_tree rt
            LEFT JOIN users u ON u.user_id = rt.user_id
            ORDER BY rt.depth DESC, rt.created_at ASC;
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
                "speaker": format_speaker_label(
                    r.full_name,
                    getattr(r, "username", None),
                    getattr(r, "current_full_name", None),
                    getattr(r, "current_username", None),
                ),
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
        """拉取本群最近 N 条时间线流水消息（时序正序返回，左连 users 补齐现名）"""
        stmt = (
            _select_message_with_user()
            .where(Message.chat_id == chat_id)
            .order_by(Message.created_at.desc(), Message.message_id.desc())
            .limit(limit)
        )
        result = await session.execute(stmt)
        rows = list(result.fetchall())
        rows.reverse()
        return [_build_working_memory_row(m, cur_fn, cur_un) for m, cur_fn, cur_un in rows]

    async def search_chat_history(
        self,
        session: AsyncSession,
        chat_id: int,
        start_time: str,
        end_time: str,
        user_ids: list[int] | None = None,
        keywords: str | None = None,
        limit: int = 50,
        order: str = "asc",
        after_message_id: int | None = None,
        before_message_id: int | None = None,
        timezone_str: str = "Asia/Shanghai",
    ) -> tuple[list[dict[str, Any]], bool]:
        """按时间范围、不可变 user_id 与关键词检索群内原始消息（左连 users 展示现名与当时昵称）"""
        try:
            st = parse_iso_with_chat_timezone(start_time, timezone_str)
            et = parse_iso_with_chat_timezone(end_time, timezone_str)
        except Exception as e:
            return [{"error": f"Invalid ISO-8601 timestamp format: {e}"}], False

        if user_ids is not None and not user_ids:
            return [], False

        conditions = [
            Message.chat_id == chat_id,
            Message.created_at >= st,
            Message.created_at <= et,
        ]
        if after_message_id is not None:
            conditions.append(Message.message_id > after_message_id)
        if before_message_id is not None:
            conditions.append(Message.message_id < before_message_id)
        if user_ids:
            conditions.append(Message.user_id.in_(user_ids))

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
                Message.user_id,
                Message.full_name,
                Message.username,
                User.current_full_name,
                User.current_username,
                Message.text,
                Message.created_at,
                Message.reply_to_message_id,
            )
            .outerjoin(User, Message.user_id == User.user_id)
            .where(and_(*conditions))
            .order_by(*order_clauses)
            .limit(actual_limit + 1)
        )
        rows = (await session.execute(stmt)).fetchall()

        has_more = len(rows) > actual_limit
        if has_more:
            rows = rows[:actual_limit]

        messages = [
            {
                "message_id": r.message_id,
                "user_id": getattr(r, "user_id", None),
                "speaker": format_speaker_label(
                    r.full_name,
                    r.username,
                    getattr(r, "current_full_name", None),
                    getattr(r, "current_username", None),
                ),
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
        timezone_str: str = "Asia/Shanghai",
    ) -> dict[str, Any]:
        """统计时间段内的关键词匹配频次并抽取样本（基于不可变 user_id 过滤，样本左连 users）"""
        try:
            st = parse_iso_with_chat_timezone(start_time, timezone_str)
            et = parse_iso_with_chat_timezone(end_time, timezone_str)
        except Exception as e:
            return {"error": f"Invalid ISO-8601 timestamp format: {e}"}

        clean_keywords = [kw.strip() for kw in keywords if kw and kw.strip()]
        if (keywords and not clean_keywords) or (user_ids is not None and not user_ids):
            return {
                "matching_count": 0,
                "keywords": keywords,
                "samples": [],
                "note": _COUNT_NOTE,
            }

        base_conditions = [
            Message.chat_id == chat_id,
            Message.created_at >= st,
            Message.created_at <= et,
        ]
        if user_ids:
            base_conditions.append(Message.user_id.in_(user_ids))

        kw_conditions = [
            func.lower(Message.text).like(_escape_like_pattern(kw)) for kw in clean_keywords
        ]
        if kw_conditions:
            base_conditions.append(or_(*kw_conditions))

        count_stmt = select(func.count()).select_from(Message).where(and_(*base_conditions))
        total_count = (await session.execute(count_stmt)).scalar() or 0

        sample_stmt = (
            select(
                Message.message_id,
                Message.user_id,
                Message.full_name,
                Message.username,
                User.current_full_name,
                User.current_username,
                Message.text,
                Message.created_at,
            )
            .outerjoin(User, Message.user_id == User.user_id)
            .where(and_(*base_conditions))
            .order_by(Message.created_at.asc(), Message.message_id.asc())
            .limit(15)
        )
        sample_res = await session.execute(sample_stmt)
        samples = [
            {
                "message_id": r.message_id,
                "user_id": getattr(r, "user_id", None),
                "speaker": format_speaker_label(
                    r.full_name,
                    r.username,
                    getattr(r, "current_full_name", None),
                    getattr(r, "current_username", None),
                ),
                "text": r.text,
                "time": format_datetime_for_chat(r.created_at, timezone_str),
            }
            for r in sample_res.fetchall()
        ]

        return {
            "matching_count": total_count,
            "keywords": keywords,
            "samples": samples,
            "note": _COUNT_NOTE,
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

    async def get_message_authorship(
        self,
        session: AsyncSession,
        chat_id: int,
        message_id: int,
    ) -> dict[str, Any] | None:
        """按 (chat_id, message_id) 轻量查询单条消息的真实作者与时间戳，用于隐式记忆验真。"""
        stmt = select(
            Message.message_id,
            Message.user_id,
            Message.is_bot,
            Message.is_self,
            Message.created_at,
        ).where(Message.chat_id == chat_id, Message.message_id == message_id)
        row = (await session.execute(stmt)).one_or_none()
        if row is None:
            return None
        return {
            "message_id": int(row.message_id),
            "user_id": int(row.user_id),
            "is_bot": bool(row.is_bot),
            "is_self": bool(row.is_self),
            "created_at": row.created_at,
        }

    @staticmethod
    def _format_context_message(
        m: Message,
        current_full_name: str | None,
        current_username: str | None,
        timezone_str: str,
        is_target: bool = False,
    ) -> dict[str, Any]:
        """格式化单条上下文消息字典"""
        return {
            "message_id": m.message_id,
            "user_id": getattr(m, "user_id", None),
            "speaker": format_speaker_label(
                m.full_name, m.username, current_full_name, current_username
            ),
            "text": m.text,
            "time": format_datetime_for_chat(m.created_at, timezone_str),
            "reply_to_message_id": m.reply_to_message_id,
            "is_target": is_target,
        }

    async def _fetch_target_with_user(
        self, session: AsyncSession, chat_id: int, message_id: int
    ) -> tuple[Message, str | None, str | None] | None:
        stmt = _select_message_with_user().where(
            Message.chat_id == chat_id, Message.message_id == message_id
        )
        row = (await session.execute(stmt)).one_or_none()
        return (row[0], row[1], row[2]) if row is not None else None

    async def _fetch_messages_before(
        self, session: AsyncSession, chat_id: int, message_id: int, limit: int
    ) -> list[tuple[Message, str | None, str | None]]:
        """拉取指定 message_id 之前的历史消息（按时序正序返回）"""
        if limit <= 0:
            return []
        stmt = (
            _select_message_with_user()
            .where(Message.chat_id == chat_id, Message.message_id < message_id)
            .order_by(Message.message_id.desc())
            .limit(limit)
        )
        rows = [(r[0], r[1], r[2]) for r in (await session.execute(stmt)).fetchall()]
        rows.reverse()
        return rows

    async def _fetch_messages_after(
        self, session: AsyncSession, chat_id: int, message_id: int, limit: int
    ) -> list[tuple[Message, str | None, str | None]]:
        """拉取指定 message_id 之后的后续消息（按时序正序返回）"""
        if limit <= 0:
            return []
        stmt = (
            _select_message_with_user()
            .where(Message.chat_id == chat_id, Message.message_id > message_id)
            .order_by(Message.message_id.asc())
            .limit(limit)
        )
        return [(r[0], r[1], r[2]) for r in (await session.execute(stmt)).fetchall()]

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

        target = await self._fetch_target_with_user(session, chat_id, message_id)
        if not target:
            return {
                "error": f"Message {message_id} not found in this chat.",
                "target_message_id": message_id,
                "target_message": None,
                "messages": [],
                "before_count": 0,
                "after_count": 0,
            }

        before_rows = await self._fetch_messages_before(session, chat_id, message_id, actual_before)
        after_rows = await self._fetch_messages_after(session, chat_id, message_id, actual_after)

        target_formatted = self._format_context_message(*target, timezone_str, True)
        all_msgs = [
            *[self._format_context_message(*r, timezone_str, False) for r in before_rows],
            target_formatted,
            *[self._format_context_message(*r, timezone_str, False) for r in after_rows],
        ]
        return {
            "target_message_id": message_id,
            "target_message": target_formatted,
            "messages": all_msgs,
            "before_count": len(before_rows),
            "after_count": len(after_rows),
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
        target = await self._fetch_target_with_user(session, chat_id, target_message_id)

        actual_before = min(max(0, before_limit), self.MAX_CONTEXT_LIMIT)
        actual_after = min(max(0, after_limit), self.MAX_CONTEXT_LIMIT)
        before_rows = await self._fetch_messages_before(
            session, chat_id, target_message_id, actual_before
        )
        after_rows = await self._fetch_messages_after(
            session, chat_id, target_message_id, actual_after
        )

        ordered = [*before_rows, *([target] if target is not None else []), *after_rows]
        return [_build_working_memory_row(m, cur_fn, cur_un) for m, cur_fn, cur_un in ordered]
