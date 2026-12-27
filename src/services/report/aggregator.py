"""群聊零成本定期报告统计聚合服务（短只读事务查 SQL，释放连接后异步线程跑 jieba 分词）。"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from src.db.repositories import ChatRepository, ReportRepository
from src.db.repositories import chat_repo as default_chat_repo
from src.db.repositories import report_repo as default_report_repo
from src.db.session import SessionFactory, async_session_factory
from src.i18n import resolve_chat_locale
from src.services.report.constants import (
    EARLY_BIRD_HOUR_END,
    EARLY_BIRD_HOUR_START,
    EARLY_BIRD_MIN_MSGS,
    MEDIA_SHARER_MIN_MSGS,
    MOST_REPLIED_MIN_COUNT,
    NIGHT_OWL_HOUR_END,
    NIGHT_OWL_HOUR_START,
    NIGHT_OWL_MIN_MSGS,
    TOP_KEYWORDS_LIMIT,
    TOP_PAIR_MIN_INTERACTIONS,
    TOP_SPEAKERS_LIMIT,
)
from src.services.report.keywords import extract_hot_keywords
from src.services.report.period import resolve_report_period
from src.services.report.types import (
    BadgeHolder,
    GroupReportData,
    HotWordStat,
    MostRepliedMessage,
    ReplyPairStat,
    ReportHighlights,
    ReportPeriod,
    SpeakerStat,
)
from src.utils.timezone import get_safe_zone_info


@dataclass(frozen=True, slots=True)
class RawReportSnapshot:
    """短只读事务内收集的原始 SQL 聚合结果（不含 CPU 密集型分词，便于立即释放 DB 连接）。"""

    chat_id: int
    chat_title: str
    timezone_str: str
    locale: str
    period: ReportPeriod
    overview: dict[str, int]
    prev_total: int
    raw_speakers: list[dict[str, Any]]
    raw_buckets: dict[int, int]
    highlights: ReportHighlights
    text_samples: list[str]


def _compute_delta_pct(current: int, previous: int) -> float | None:
    if previous <= 0:
        return None
    return round(((current - previous) / previous) * 100.0, 1)


def _normalize_buckets(raw_buckets: dict[int, int], period: ReportPeriod) -> tuple[int, ...]:
    start_key = 0 if period.bucket_kind == "hour" else 1
    return tuple(int(raw_buckets.get(start_key + i, 0)) for i in range(period.bucket_count))


def _find_peak_bucket(buckets: tuple[int, ...]) -> tuple[int, int]:
    if not buckets:
        return 0, 0
    peak_idx = max(range(len(buckets)), key=lambda i: buckets[i])
    return peak_idx, buckets[peak_idx]


def _to_badge(raw: dict[str, Any] | None) -> BadgeHolder | None:
    if not raw:
        return None
    return BadgeHolder(
        user_id=int(raw["user_id"]),
        display_name=str(raw["display_name"]),
        count=int(raw["count"]),
    )


def _build_highlights(
    night_owl_raw: dict[str, Any] | None,
    early_bird_raw: dict[str, Any] | None,
    media_raw: dict[str, Any] | None,
    most_replied_raw: dict[str, Any] | None,
    top_pair_raw: dict[str, Any] | None,
) -> ReportHighlights:
    most_replied = (
        MostRepliedMessage(
            message_id=int(most_replied_raw["message_id"]),
            user_id=int(most_replied_raw["user_id"]),
            display_name=str(most_replied_raw["display_name"]),
            text=str(most_replied_raw["text"]),
            reply_count=int(most_replied_raw["reply_count"]),
        )
        if most_replied_raw
        else None
    )
    top_pair = (
        ReplyPairStat(
            user_a_id=int(top_pair_raw["user_a_id"]),
            user_b_id=int(top_pair_raw["user_b_id"]),
            user_a_name=str(top_pair_raw["user_a_name"]),
            user_b_name=str(top_pair_raw["user_b_name"]),
            count=int(top_pair_raw["count"]),
        )
        if top_pair_raw
        else None
    )
    return ReportHighlights(
        night_owl=_to_badge(night_owl_raw),
        early_bird=_to_badge(early_bird_raw),
        media_sharer=_to_badge(media_raw),
        most_replied=most_replied,
        top_pair=top_pair,
    )


class ReportAggregatorService:
    """零成本群聊统计报告聚合器（纯 SQL + 线程隔离的本地 jieba 分词，无外部 API 请求）。"""

    def __init__(
        self,
        r_repo: ReportRepository = default_report_repo,
        c_repo: ChatRepository = default_chat_repo,
    ) -> None:
        self.report_repo = r_repo
        self.chat_repo = c_repo

    async def fetch_raw_snapshot_in_session(
        self,
        session: AsyncSession,
        *,
        chat_id: int,
        chat_title: str,
        timezone_str: str,
        locale: str,
        period: ReportPeriod,
    ) -> RawReportSnapshot:
        """在短只读事务内仅执行 SQL 聚合与文本抽样，绝不阻塞事件循环或长占连接。"""
        safe_tz = get_safe_zone_info(timezone_str).key
        overview = await self.report_repo.get_period_overview(
            session, chat_id, period.start_utc, period.end_utc
        )
        prev_total = await self.report_repo.count_period_messages(
            session, chat_id, period.prev_start_utc, period.prev_end_utc
        )
        if overview["total_messages"] == 0:
            return RawReportSnapshot(
                chat_id=chat_id,
                chat_title=chat_title,
                timezone_str=safe_tz,
                locale=locale,
                period=period,
                overview=overview,
                prev_total=prev_total,
                raw_speakers=[],
                raw_buckets={},
                highlights=ReportHighlights(),
                text_samples=[],
            )

        raw_speakers = await self.report_repo.get_top_speakers(
            session, chat_id, period.start_utc, period.end_utc, limit=TOP_SPEAKERS_LIMIT
        )
        raw_buckets = await self.report_repo.get_activity_buckets(
            session,
            chat_id,
            period.start_utc,
            period.end_utc,
            timezone_str=safe_tz,
            bucket_kind=period.bucket_kind,
        )
        highlights = await self._collect_highlights(session, chat_id, period, safe_tz)
        text_samples = await self.report_repo.fetch_text_samples(
            session, chat_id, period.start_utc, period.end_utc
        )
        return RawReportSnapshot(
            chat_id=chat_id,
            chat_title=chat_title,
            timezone_str=safe_tz,
            locale=locale,
            period=period,
            overview=overview,
            prev_total=prev_total,
            raw_speakers=raw_speakers,
            raw_buckets=raw_buckets,
            highlights=highlights,
            text_samples=text_samples,
        )

    async def finalize_snapshot_async(self, snapshot: RawReportSnapshot) -> GroupReportData:
        """释放 DB 连接后，在工作线程运行 jieba 热词提取并拼装最终 GroupReportData。"""
        if snapshot.overview["total_messages"] == 0:
            return self._build_empty_report(
                chat_id=snapshot.chat_id,
                chat_title=snapshot.chat_title,
                timezone_str=snapshot.timezone_str,
                locale=snapshot.locale,
                period=snapshot.period,
                prev_total=snapshot.prev_total,
            )
        hot_words = (
            await asyncio.to_thread(
                extract_hot_keywords, snapshot.text_samples, limit=TOP_KEYWORDS_LIMIT
            )
            if snapshot.text_samples
            else ()
        )
        return self._assemble_report(snapshot, hot_words=hot_words)

    async def collect_in_session(
        self,
        session: AsyncSession,
        *,
        chat_id: int,
        chat_title: str,
        timezone_str: str,
        locale: str,
        period: ReportPeriod,
    ) -> GroupReportData:
        """兼容直调入口：拉取原始快照后组装完整报告（生产路径优先用 build_report / 分离两步）。"""
        snapshot = await self.fetch_raw_snapshot_in_session(
            session,
            chat_id=chat_id,
            chat_title=chat_title,
            timezone_str=timezone_str,
            locale=locale,
            period=period,
        )
        return await self.finalize_snapshot_async(snapshot)

    async def _collect_highlights(
        self,
        session: AsyncSession,
        chat_id: int,
        period: ReportPeriod,
        safe_tz: str,
    ) -> ReportHighlights:
        night_owl = await self.report_repo.get_time_window_top_speaker(
            session,
            chat_id,
            period.start_utc,
            period.end_utc,
            timezone_str=safe_tz,
            hour_start=NIGHT_OWL_HOUR_START,
            hour_end=NIGHT_OWL_HOUR_END,
            min_count=NIGHT_OWL_MIN_MSGS,
        )
        early_bird = await self.report_repo.get_time_window_top_speaker(
            session,
            chat_id,
            period.start_utc,
            period.end_utc,
            timezone_str=safe_tz,
            hour_start=EARLY_BIRD_HOUR_START,
            hour_end=EARLY_BIRD_HOUR_END,
            min_count=EARLY_BIRD_MIN_MSGS,
        )
        media_sharer = await self.report_repo.get_top_media_sharer(
            session, chat_id, period.start_utc, period.end_utc, min_count=MEDIA_SHARER_MIN_MSGS
        )
        most_replied = await self.report_repo.get_most_replied_message(
            session, chat_id, period.start_utc, period.end_utc, min_replies=MOST_REPLIED_MIN_COUNT
        )
        top_pair = await self.report_repo.get_top_reply_pair(
            session,
            chat_id,
            period.start_utc,
            period.end_utc,
            min_interactions=TOP_PAIR_MIN_INTERACTIONS,
        )
        return _build_highlights(night_owl, early_bird, media_sharer, most_replied, top_pair)

    @staticmethod
    def _assemble_report(
        snapshot: RawReportSnapshot,
        *,
        hot_words: tuple[HotWordStat, ...],
    ) -> GroupReportData:
        overview = snapshot.overview
        total = overview["total_messages"]
        buckets = _normalize_buckets(snapshot.raw_buckets, snapshot.period)
        peak_idx, peak_count = _find_peak_bucket(buckets)
        speakers = tuple(
            SpeakerStat(
                user_id=s["user_id"],
                display_name=s["display_name"],
                count=s["count"],
                share_pct=round((s["count"] / total) * 100.0, 1) if total > 0 else 0.0,
            )
            for s in snapshot.raw_speakers
        )
        media_total = (
            overview["photo_count"]
            + overview["sticker_count"]
            + overview["voice_count"]
            + overview["video_count"]
            + overview["document_count"]
        )
        reply_rate = round((overview["reply_count"] / total) * 100.0, 1) if total > 0 else 0.0
        return GroupReportData(
            chat_id=snapshot.chat_id,
            chat_title=snapshot.chat_title,
            timezone_str=snapshot.timezone_str,
            locale=snapshot.locale,
            period=snapshot.period,
            total_messages=total,
            prev_total_messages=snapshot.prev_total,
            delta_pct=_compute_delta_pct(total, snapshot.prev_total),
            active_users=overview["active_users"],
            reply_count=overview["reply_count"],
            reply_rate_pct=reply_rate,
            media_total=media_total,
            photo_count=overview["photo_count"],
            sticker_count=overview["sticker_count"],
            voice_count=overview["voice_count"],
            video_count=overview["video_count"],
            document_count=overview["document_count"],
            activity_buckets=buckets,
            peak_bucket_index=peak_idx,
            peak_count=peak_count,
            active_buckets=sum(1 for b in buckets if b > 0),
            top_speakers=speakers,
            hot_words=hot_words,
            highlights=snapshot.highlights,
        )

    @staticmethod
    def _build_empty_report(
        *,
        chat_id: int,
        chat_title: str,
        timezone_str: str,
        locale: str,
        period: ReportPeriod,
        prev_total: int,
    ) -> GroupReportData:
        return GroupReportData(
            chat_id=chat_id,
            chat_title=chat_title,
            timezone_str=timezone_str,
            locale=locale,
            period=period,
            total_messages=0,
            prev_total_messages=prev_total,
            delta_pct=_compute_delta_pct(0, prev_total),
            active_users=0,
            reply_count=0,
            reply_rate_pct=0.0,
            media_total=0,
            photo_count=0,
            sticker_count=0,
            voice_count=0,
            video_count=0,
            document_count=0,
            activity_buckets=(0,) * period.bucket_count,
            peak_bucket_index=0,
            peak_count=0,
            active_buckets=0,
            top_speakers=(),
            hot_words=(),
            highlights=ReportHighlights(),
        )

    async def build_report(
        self,
        session_factory: SessionFactory | None,
        *,
        chat_id: int,
        report_type: str,
        now_utc: datetime | None = None,
        current_period: bool = False,
        period_override: ReportPeriod | None = None,
        locale_override: str | None = None,
    ) -> GroupReportData | None:
        """短只读事务采集原始 SQL 数据 -> 退出事务释放连接 -> 工作线程分词组装报告。"""
        factory = session_factory or async_session_factory
        async with factory() as session:
            chat = await self.chat_repo.get_chat(session, chat_id)
            if chat is None:
                return None
            safe_tz = get_safe_zone_info(str(chat.timezone or "Asia/Shanghai")).key
            title = str(chat.title or f"Chat {chat_id}")
            raw_lang = getattr(chat, "language", None)
            locale = locale_override or resolve_chat_locale(
                raw_lang if isinstance(raw_lang, str) else None
            )
            period = period_override or resolve_report_period(
                report_type, safe_tz, now_utc=now_utc, current_period=current_period
            )
            snapshot = await self.fetch_raw_snapshot_in_session(
                session,
                chat_id=chat_id,
                chat_title=title,
                timezone_str=safe_tz,
                locale=locale,
                period=period,
            )
        return await self.finalize_snapshot_async(snapshot)


report_aggregator = ReportAggregatorService()
