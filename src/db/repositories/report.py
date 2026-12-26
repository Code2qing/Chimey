"""群聊零成本定期报告配置与纯 SQL 统计聚合仓储层。"""

from __future__ import annotations

import inspect
from datetime import datetime
from typing import Any

from sqlalchemy import Integer, case, cast, desc, func, or_, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.models import Chat, Message, User
from src.db.report_models import (
    DEFAULT_REPORT_MIN_MESSAGES,
    MAX_REPORT_MIN_MESSAGES,
    MIN_REPORT_MIN_MESSAGES,
    REPORT_PERIOD_ATTR_MAP,
    ChatReportConfig,
)
from src.db.repositories.base import BaseRepository

_KEYWORD_SAMPLE_CAP = 5000


def _human_period_filters(chat_id: int, start_utc: datetime, end_utc: datetime) -> tuple:
    """统一的非 Bot 群友消息时段过滤条件。"""
    return (
        Message.chat_id == chat_id,
        Message.is_bot.is_(False),
        Message.created_at >= start_utc,
        Message.created_at < end_utc,
    )


class ReportRepository(BaseRepository[ChatReportConfig]):
    """群聊定期报告配置与聚合指标查询仓储（零 LLM 开销）。"""

    def __init__(self) -> None:
        super().__init__(ChatReportConfig)

    async def get_config(self, session: AsyncSession, chat_id: int) -> ChatReportConfig | None:
        stmt = (
            select(ChatReportConfig)
            .where(ChatReportConfig.chat_id == chat_id)
            .execution_options(populate_existing=True)
        )
        res = await session.execute(stmt)
        val = res.scalar_one_or_none()
        if inspect.isawaitable(val):
            val.close()
            return None
        return val if isinstance(val, ChatReportConfig) else None

    async def upsert_config(
        self,
        session: AsyncSession,
        chat_id: int,
        *,
        daily_enabled: bool | None = None,
        weekly_enabled: bool | None = None,
        monthly_enabled: bool | None = None,
        min_messages: int | None = None,
    ) -> ChatReportConfig:
        """幂等创建或局部更新单群报告配置。"""
        values: dict[str, Any] = {"chat_id": chat_id}
        updates: dict[str, Any] = {}
        for field_name, val in (
            ("daily_enabled", daily_enabled),
            ("weekly_enabled", weekly_enabled),
            ("monthly_enabled", monthly_enabled),
        ):
            if val is not None:
                values[field_name] = bool(val)
                updates[field_name] = bool(val)
        if min_messages is not None:
            clamped = max(MIN_REPORT_MIN_MESSAGES, min(MAX_REPORT_MIN_MESSAGES, int(min_messages)))
            values["min_messages"] = clamped
            updates["min_messages"] = clamped

        stmt = insert(ChatReportConfig).values(**values)
        set_dict = {**updates, "updated_at": func.now()} if updates else {"chat_id": chat_id}
        stmt = stmt.on_conflict_do_update(
            index_elements=["chat_id"],
            set_=set_dict,
        )
        await session.execute(stmt)
        await session.flush()
        cfg = await self.get_config(session, chat_id)
        assert cfg is not None
        return cfg

    async def mark_period_delivered(
        self,
        session: AsyncSession,
        chat_id: int,
        report_type: str,
        period_key: str,
    ) -> None:
        """原子记录已处理/已发送的报告周期游标，防止重复推送。"""
        col_name = REPORT_PERIOD_ATTR_MAP.get(report_type)
        if col_name is None:
            raise ValueError(f"Unsupported report_type: {report_type}")
        stmt = insert(ChatReportConfig).values(
            chat_id=chat_id,
            min_messages=DEFAULT_REPORT_MIN_MESSAGES,
            **{col_name: period_key},
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=["chat_id"],
            set_={col_name: period_key, "updated_at": func.now()},
        )
        await session.execute(stmt)

    async def list_enabled_chats(
        self, session: AsyncSession
    ) -> list[tuple[Chat, ChatReportConfig]]:
        """列出全部已激活且至少开启一项定期报告的群组及其配置。"""
        stmt = (
            select(Chat, ChatReportConfig)
            .join(ChatReportConfig, Chat.chat_id == ChatReportConfig.chat_id)
            .where(
                Chat.is_active.is_(True),
                or_(
                    ChatReportConfig.daily_enabled.is_(True),
                    ChatReportConfig.weekly_enabled.is_(True),
                    ChatReportConfig.monthly_enabled.is_(True),
                ),
            )
            .order_by(Chat.chat_id.asc())
        )
        rows = (await session.execute(stmt)).all()
        return [(row[0], row[1]) for row in rows]

    async def get_period_overview(
        self,
        session: AsyncSession,
        chat_id: int,
        start_utc: datetime,
        end_utc: datetime,
    ) -> dict[str, int]:
        """统计指定时段内的总消息数、活跃人数、回复数与各媒体类型计数。"""
        stmt = select(
            func.count(Message.id).label("total_messages"),
            func.count(func.distinct(Message.user_id)).label("active_users"),
            func.sum(case((Message.reply_to_message_id.is_not(None), 1), else_=0)).label("reply_count"),
            func.sum(case((Message.media_type == "photo", 1), else_=0)).label("photo_count"),
            func.sum(case((Message.media_type == "sticker", 1), else_=0)).label("sticker_count"),
            func.sum(case((Message.media_type == "voice", 1), else_=0)).label("voice_count"),
            func.sum(case((Message.media_type == "video", 1), else_=0)).label("video_count"),
            func.sum(case((Message.media_type == "document", 1), else_=0)).label("document_count"),
        ).where(*_human_period_filters(chat_id, start_utc, end_utc))
        row = (await session.execute(stmt)).one()
        return {
            "total_messages": int(row.total_messages or 0),
            "active_users": int(row.active_users or 0),
            "reply_count": int(row.reply_count or 0),
            "photo_count": int(row.photo_count or 0),
            "sticker_count": int(row.sticker_count or 0),
            "voice_count": int(row.voice_count or 0),
            "video_count": int(row.video_count or 0),
            "document_count": int(row.document_count or 0),
        }

    async def count_period_messages(
        self,
        session: AsyncSession,
        chat_id: int,
        start_utc: datetime,
        end_utc: datetime,
    ) -> int:
        """统计对比周期内的非 Bot 消息总数（用于环比涨跌幅计算）。"""
        stmt = select(func.count(Message.id)).where(
            *_human_period_filters(chat_id, start_utc, end_utc)
        )
        return int((await session.execute(stmt)).scalar() or 0)

    async def get_top_speakers(
        self,
        session: AsyncSession,
        chat_id: int,
        start_utc: datetime,
        end_utc: datetime,
        *,
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        """按不可变 user_id 聚合话痨榜 Top N，联查 users 展示最新昵称。"""
        msg_cnt = func.count(Message.id).label("msg_count")
        display_name = func.coalesce(User.current_full_name, func.max(Message.full_name)).label(
            "display_name"
        )
        stmt = (
            select(Message.user_id, display_name, msg_cnt)
            .outerjoin(User, User.user_id == Message.user_id)
            .where(*_human_period_filters(chat_id, start_utc, end_utc))
            .group_by(Message.user_id, User.current_full_name)
            .order_by(desc(msg_cnt), Message.user_id.asc())
            .limit(limit)
        )
        rows = (await session.execute(stmt)).all()
        return [
            {
                "user_id": int(r.user_id),
                "display_name": str(r.display_name or "Member"),
                "count": int(r.msg_count),
            }
            for r in rows
        ]

    async def get_activity_buckets(
        self,
        session: AsyncSession,
        chat_id: int,
        start_utc: datetime,
        end_utc: datetime,
        *,
        timezone_str: str,
        bucket_kind: str,
    ) -> dict[int, int]:
        """按群本地时区聚合时段活跃分布（hour: 0..23 / isodow: 1..7 / day: 1..31）。"""
        local_ts = func.timezone(timezone_str, Message.created_at)
        extract_map = {"hour": "hour", "isodow": "isodow", "day": "day"}
        pg_field = extract_map.get(bucket_kind)
        if pg_field is None:
            raise ValueError(f"Unsupported bucket_kind: {bucket_kind}")
        bucket_expr = cast(func.extract(pg_field, local_ts), Integer).label("bucket")
        stmt = (
            select(bucket_expr, func.count(Message.id).label("cnt"))
            .where(*_human_period_filters(chat_id, start_utc, end_utc))
            .group_by(bucket_expr)
            .order_by(bucket_expr.asc())
        )
        rows = (await session.execute(stmt)).all()
        return {int(r.bucket): int(r.cnt) for r in rows if r.bucket is not None}

    async def get_time_window_top_speaker(
        self,
        session: AsyncSession,
        chat_id: int,
        start_utc: datetime,
        end_utc: datetime,
        *,
        timezone_str: str,
        hour_start: int,
        hour_end: int,
        min_count: int = 3,
    ) -> dict[str, Any] | None:
        """获取指定本地小时区间内发言最多者（如深夜修仙王 0..5 点 / 早起鸟 6..9 点）。"""
        local_hour = cast(func.extract("hour", func.timezone(timezone_str, Message.created_at)), Integer)
        msg_cnt = func.count(Message.id).label("cnt")
        display_name = func.coalesce(User.current_full_name, func.max(Message.full_name)).label(
            "display_name"
        )
        stmt = (
            select(Message.user_id, display_name, msg_cnt)
            .outerjoin(User, User.user_id == Message.user_id)
            .where(
                *_human_period_filters(chat_id, start_utc, end_utc),
                local_hour >= hour_start,
                local_hour <= hour_end,
            )
            .group_by(Message.user_id, User.current_full_name)
            .having(func.count(Message.id) >= min_count)
            .order_by(desc(msg_cnt), Message.user_id.asc())
            .limit(1)
        )
        row = (await session.execute(stmt)).one_or_none()
        if row is None:
            return None
        return {
            "user_id": int(row.user_id),
            "display_name": str(row.display_name or "Member"),
            "count": int(row.cnt),
        }

    async def get_top_media_sharer(
        self,
        session: AsyncSession,
        chat_id: int,
        start_utc: datetime,
        end_utc: datetime,
        *,
        min_count: int = 3,
    ) -> dict[str, Any] | None:
        """获取时段内发送图片/贴纸/语音/视频最多的分享达人。"""
        msg_cnt = func.count(Message.id).label("cnt")
        display_name = func.coalesce(User.current_full_name, func.max(Message.full_name)).label(
            "display_name"
        )
        stmt = (
            select(Message.user_id, display_name, msg_cnt)
            .outerjoin(User, User.user_id == Message.user_id)
            .where(
                *_human_period_filters(chat_id, start_utc, end_utc),
                Message.media_type != "text",
            )
            .group_by(Message.user_id, User.current_full_name)
            .having(func.count(Message.id) >= min_count)
            .order_by(desc(msg_cnt), Message.user_id.asc())
            .limit(1)
        )
        row = (await session.execute(stmt)).one_or_none()
        if row is None:
            return None
        return {
            "user_id": int(row.user_id),
            "display_name": str(row.display_name or "Member"),
            "count": int(row.cnt),
        }

    async def get_most_replied_message(
        self,
        session: AsyncSession,
        chat_id: int,
        start_utc: datetime,
        end_utc: datetime,
        *,
        min_replies: int = 2,
    ) -> dict[str, Any] | None:
        """获取时段内被直接回复次数最多的人类消息（先 CTE 仅按 ID 聚合，避免无界 TEXT 参与 GROUP BY）。"""
        sql = text(
            """
            WITH reply_counts AS (
                SELECT
                    reply.reply_to_message_id AS target_msg_id,
                    COUNT(*) AS reply_count
                FROM messages reply
                WHERE reply.chat_id = :chat_id
                  AND reply.is_bot IS FALSE
                  AND reply.reply_to_message_id IS NOT NULL
                  AND reply.created_at >= :start_utc
                  AND reply.created_at < :end_utc
                GROUP BY reply.reply_to_message_id
                HAVING COUNT(*) >= :min_replies
            ),
            top_target AS (
                SELECT
                    target.message_id,
                    target.user_id,
                    target.full_name,
                    target.text,
                    rc.reply_count
                FROM reply_counts rc
                JOIN messages target
                  ON target.chat_id = :chat_id
                 AND target.message_id = rc.target_msg_id
                WHERE target.is_bot IS FALSE
                ORDER BY rc.reply_count DESC, target.message_id DESC
                LIMIT 1
            )
            SELECT
                t.message_id AS message_id,
                t.user_id AS user_id,
                COALESCE(u.current_full_name, t.full_name, 'Member') AS display_name,
                t.text AS text,
                t.reply_count AS reply_count
            FROM top_target t
            LEFT JOIN users u ON u.user_id = t.user_id
            """
        )
        row = (
            await session.execute(
                sql,
                {
                    "chat_id": chat_id,
                    "start_utc": start_utc,
                    "end_utc": end_utc,
                    "min_replies": min_replies,
                },
            )
        ).one_or_none()
        if row is None:
            return None
        return {
            "message_id": int(row.message_id),
            "user_id": int(row.user_id),
            "display_name": str(row.display_name or "Member"),
            "text": str(row.text or ""),
            "reply_count": int(row.reply_count),
        }

    async def get_top_reply_pair(
        self,
        session: AsyncSession,
        chat_id: int,
        start_utc: datetime,
        end_utc: datetime,
        *,
        min_interactions: int = 3,
    ) -> dict[str, Any] | None:
        """获取时段内双向互相回复最频繁的一对群友（要求双方均有回复，昵称缺失回退 messages.full_name）。"""
        sql = text(
            """
            WITH pairs AS (
                SELECT
                    LEAST(reply.user_id, target.user_id) AS uid_a,
                    GREATEST(reply.user_id, target.user_id) AS uid_b,
                    COUNT(*) AS interaction_count,
                    MAX(CASE WHEN reply.user_id = LEAST(reply.user_id, target.user_id) THEN reply.full_name ELSE target.full_name END) AS msg_name_a,
                    MAX(CASE WHEN reply.user_id = GREATEST(reply.user_id, target.user_id) THEN reply.full_name ELSE target.full_name END) AS msg_name_b
                FROM messages reply
                JOIN messages target
                  ON target.chat_id = reply.chat_id
                 AND target.message_id = reply.reply_to_message_id
                WHERE reply.chat_id = :chat_id
                  AND reply.is_bot IS FALSE
                  AND target.is_bot IS FALSE
                  AND reply.reply_to_message_id IS NOT NULL
                  AND reply.user_id != target.user_id
                  AND reply.user_id > 0
                  AND target.user_id > 0
                  AND reply.created_at >= :start_utc
                  AND reply.created_at < :end_utc
                GROUP BY LEAST(reply.user_id, target.user_id), GREATEST(reply.user_id, target.user_id)
                HAVING COUNT(*) >= :min_interactions
                   AND COUNT(DISTINCT reply.user_id) = 2
                ORDER BY COUNT(*) DESC, uid_a ASC, uid_b ASC
                LIMIT 1
            )
            SELECT
                p.uid_a,
                p.uid_b,
                p.interaction_count,
                COALESCE(ua.current_full_name, p.msg_name_a, 'Member') AS name_a,
                COALESCE(ub.current_full_name, p.msg_name_b, 'Member') AS name_b
            FROM pairs p
            LEFT JOIN users ua ON ua.user_id = p.uid_a
            LEFT JOIN users ub ON ub.user_id = p.uid_b
            """
        )
        row = (
            await session.execute(
                sql,
                {
                    "chat_id": chat_id,
                    "start_utc": start_utc,
                    "end_utc": end_utc,
                    "min_interactions": min_interactions,
                },
            )
        ).one_or_none()
        if row is None:
            return None
        return {
            "user_a_id": int(row.uid_a),
            "user_b_id": int(row.uid_b),
            "user_a_name": str(row.name_a or "Member"),
            "user_b_name": str(row.name_b or "Member"),
            "count": int(row.interaction_count),
        }

    async def fetch_text_samples(
        self,
        session: AsyncSession,
        chat_id: int,
        start_utc: datetime,
        end_utc: datetime,
        *,
        limit: int = _KEYWORD_SAMPLE_CAP,
    ) -> list[str]:
        """抽取时段内有界数量的非 Bot 文本消息用于本地 jieba 热词统计。"""
        stmt = (
            select(Message.text)
            .where(
                *_human_period_filters(chat_id, start_utc, end_utc),
                Message.text != "",
            )
            .order_by(Message.created_at.desc(), Message.message_id.desc())
            .limit(limit)
        )
        rows = (await session.execute(stmt)).scalars().all()
        return [str(txt) for txt in rows if txt]


report_repo = ReportRepository()
