"""群聊零成本日报 / 周报 / 月报零点定时投递后台守护 Worker。"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import UTC, datetime
from typing import Any

import redis.asyncio as aioredis
from aiogram import Bot
from aiogram.exceptions import TelegramForbiddenError
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.bot.manager import BotManager
from src.db.redis import get_redis_client
from src.db.report_models import DEFAULT_REPORT_MIN_MESSAGES, ChatReportConfig
from src.db.repositories import ChatRepository, ReportRepository
from src.db.repositories import chat_repo as default_chat_repo
from src.db.repositories import report_repo as default_report_repo
from src.db.session import SessionFactory, async_session_factory
from src.i18n import resolve_chat_locale
from src.services.report.aggregator import ReportAggregatorService, report_aggregator
from src.services.report.constants import (
    DEFAULT_REPORT_WORKER_INTERVAL_SECONDS,
    REPORT_DELIVERY_LOCK_PERSIST_TTL_SECONDS,
    REPORT_DELIVERY_LOCK_TTL_SECONDS,
    REPORT_ENABLED_ATTR_MAP,
    REPORT_PERIOD_ATTR_MAP,
)
from src.services.report.delivery import (
    build_report_switcher_keyboard,
    resolve_chat_username_safe,
    send_report_card,
)
from src.services.report.period import evaluate_due_scheduled_reports
from src.services.report.types import GroupReportData, ReportPeriod
from src.utils.timezone import get_safe_zone_info
from src.workers.lifecycle import StoppableWorkerMixin

logger = logging.getLogger("chimey.report.worker")

_BACKOFF_BASE_SECONDS = 60.0
_BACKOFF_MAX_SECONDS = 600.0


class ReportWorker(StoppableWorkerMixin):
    """按各群本地时区在零点窗口自动生成并发送零成本日报 / 周报 / 月报卡片。

    架构保障：
    - UoW 短事务边界：只读聚合 -> 释放 DB 连接后工作线程分词 + 渲染 PNG + 调 Telegram API -> 短写事务更新游标；
    - 双重防重：Redis 分布式锁 + DB 持久化周期游标，容器重启不重发、发图成功落库异常时保留长锁杜绝重发；
    - 容错隔离：单群异常绝不中断同轮其他群组；被踢/禁言等永久错误静默跳过当窗，不再高频刷日志。
    """

    def __init__(
        self,
        bot: Bot | None = None,
        *,
        bot_manager: BotManager | None = None,
        session_factory: SessionFactory | async_sessionmaker = async_session_factory,
        redis_client: aioredis.Redis | None = None,
        r_repo: ReportRepository = default_report_repo,
        c_repo: ChatRepository = default_chat_repo,
        aggregator: ReportAggregatorService = report_aggregator,
        poll_interval: float = DEFAULT_REPORT_WORKER_INTERVAL_SECONDS,
    ) -> None:
        self.bot = bot
        self.bot_manager = bot_manager
        self.session_factory = session_factory
        self.redis_client = redis_client or get_redis_client()
        self.report_repo = r_repo
        self.chat_repo = c_repo
        self.aggregator = aggregator
        self.poll_interval = poll_interval
        self._init_lifecycle()
        self._backoff_until: dict[int, float] = {}
        self._consecutive_failures: dict[int, int] = {}

    def _is_in_backoff(self, chat_id: int) -> bool:
        return time.monotonic() < self._backoff_until.get(chat_id, 0.0)

    def _record_failure_backoff(self, chat_id: int) -> float:
        fails = self._consecutive_failures.get(chat_id, 0) + 1
        self._consecutive_failures[chat_id] = fails
        delay = min(_BACKOFF_BASE_SECONDS * (2 ** (fails - 1)), _BACKOFF_MAX_SECONDS)
        self._backoff_until[chat_id] = time.monotonic() + delay
        return delay

    def _clear_failure_backoff(self, chat_id: int) -> None:
        self._consecutive_failures.pop(chat_id, None)
        self._backoff_until.pop(chat_id, None)

    def _prune_expired_backoffs(self) -> None:
        """定期清理已过期的退避状态，防止长时间运行后内存字典无限累积。"""
        now = time.monotonic()
        expired = [cid for cid, until in self._backoff_until.items() if now >= until]
        for cid in expired:
            self._backoff_until.pop(cid, None)
            self._consecutive_failures.pop(cid, None)

    def _resolve_sender_bot(self, chat_bot_id: int | None) -> Bot | None:
        """解析负责发送的 Bot 实例（与 ProactiveWorker 对齐：多 Bot 未绑定时返回 None 防发错群）。"""
        if self.bot_manager is not None:
            if chat_bot_id is None and len(self.bot_manager.get_all_bots()) > 1:
                return None
            return self.bot_manager.get_bot(chat_bot_id)
        return self.bot

    async def _acquire_delivery_lock(self, chat_id: int, period: ReportPeriod) -> str | None:
        lock_key = f"tg:report:lock:{chat_id}:{period.report_type}:{period.period_key}"
        try:
            acquired = bool(
                await self.redis_client.set(
                    lock_key, "1", ex=REPORT_DELIVERY_LOCK_TTL_SECONDS, nx=True
                )
            )
            return lock_key if acquired else None
        except Exception as exc:
            logger.warning("获取报告投递 Redis 锁失败，本轮暂缓投递以防多实例重发 (chat=%s): %s", chat_id, exc)
            return None

    async def _release_delivery_lock(self, lock_key: str | None) -> None:
        if not lock_key:
            return
        try:
            await self.redis_client.delete(lock_key)
        except Exception:
            pass

    async def _extend_delivery_lock(self, lock_key: str | None) -> None:
        """消息已送达但 DB 游标写入失败时，延长锁 TTL 覆盖整个零点窗口，杜绝重复发送。"""
        if not lock_key:
            return
        try:
            await self.redis_client.expire(lock_key, REPORT_DELIVERY_LOCK_PERSIST_TTL_SECONDS)
        except Exception:
            pass

    async def _load_report_if_undelivered(
        self,
        chat: Any,
        period: ReportPeriod,
    ) -> tuple[GroupReportData | None, int]:
        """短只读事务复核激活态、开关与游标并采样 SQL，释放连接后再在工作线程分词。"""
        chat_id = int(chat.chat_id)
        safe_tz = get_safe_zone_info(str(getattr(chat, "timezone", None) or "Asia/Shanghai")).key
        title = str(getattr(chat, "title", None) or f"Chat {chat_id}")
        raw_lang = getattr(chat, "language", None)
        locale = resolve_chat_locale(raw_lang if isinstance(raw_lang, str) else None)
        period_attr = REPORT_PERIOD_ATTR_MAP[period.report_type]
        enabled_attr = REPORT_ENABLED_ATTR_MAP[period.report_type]

        async with self.session_factory() as session:
            fresh_chat = await self.chat_repo.get_chat(session, chat_id)
            if fresh_chat is not None and not getattr(fresh_chat, "is_active", True):
                return None, DEFAULT_REPORT_MIN_MESSAGES
            fresh_cfg = await self.report_repo.get_config(session, chat_id)
            if (
                fresh_cfg is None
                or not getattr(fresh_cfg, enabled_attr, False)
                or getattr(fresh_cfg, period_attr, None) == period.period_key
            ):
                return None, DEFAULT_REPORT_MIN_MESSAGES
            min_msgs = int(getattr(fresh_cfg, "min_messages", DEFAULT_REPORT_MIN_MESSAGES))
            snapshot = await self.aggregator.fetch_raw_snapshot_in_session(
                session,
                chat_id=chat_id,
                chat_title=title,
                timezone_str=safe_tz,
                locale=locale,
                period=period,
            )

        data = await self.aggregator.finalize_snapshot_async(snapshot)
        return data, min_msgs

    async def _mark_delivered(self, chat_id: int, period: ReportPeriod) -> None:
        async with self.session_factory.begin() as session:
            await self.report_repo.mark_period_delivered(
                session, chat_id, period.report_type, period.period_key
            )

    async def _deliver_one_period(self, chat: Any, period: ReportPeriod) -> bool:
        """执行单群单个到期周期的聚合、静音阈值校验、卡片发送与游标落库。"""
        chat_id = int(chat.chat_id)
        bot = self._resolve_sender_bot(getattr(chat, "bot_id", None))
        if bot is None:
            logger.warning("群组 %s 跳过定时报告（未找到可用在线负责 Bot）", chat_id)
            return False

        lock_key = await self._acquire_delivery_lock(chat_id, period)
        if lock_key is None:
            return False

        delivered = False
        try:
            data, min_msgs = await self._load_report_if_undelivered(chat, period)
            if data is None:
                return False
            if data.total_messages < min_msgs:
                await self._mark_delivered(chat_id, period)
                logger.info(
                    "📊 [Report Skipped] Chat: %s | Type: %s (%s) | Msgs: %d < min %d",
                    chat_id,
                    period.report_type,
                    period.period_key,
                    data.total_messages,
                    min_msgs,
                )
                return False

            chat_username = await resolve_chat_username_safe(bot, chat_id)
            await send_report_card(
                bot,
                chat_id,
                data,
                chat_username=chat_username,
                disable_notification=True,
                reply_markup=build_report_switcher_keyboard(data.locale),
            )
            delivered = True
            await self._mark_delivered(chat_id, period)
            self._clear_failure_backoff(chat_id)
            logger.info(
                "📊 [Report Sent] Chat: %s | Type: %s (%s) | Msgs: %d | Users: %d",
                chat_id,
                period.report_type,
                period.period_key,
                data.total_messages,
                data.active_users,
            )
            return True
        except TelegramForbiddenError as exc:
            logger.warning(
                "🚫 [Report Forbidden] Chat: %s | Type: %s (%s) | Bot 无发信权限或已被移出，本窗跳过: %s",
                chat_id,
                period.report_type,
                period.period_key,
                exc,
            )
            try:
                await self._mark_delivered(chat_id, period)
            except Exception:
                await self._extend_delivery_lock(lock_key)
            self._record_failure_backoff(chat_id)
            return False
        except Exception as exc:
            if delivered:
                await self._extend_delivery_lock(lock_key)
                logger.error(
                    "⚠️ [Report Cursor Persist Failed] Chat: %s | Type: %s (%s) | 卡片已送达，已延长锁防重发 | Error: %s",
                    chat_id,
                    period.report_type,
                    period.period_key,
                    exc,
                    exc_info=True,
                )
                return True
            delay = self._record_failure_backoff(chat_id)
            await self._release_delivery_lock(lock_key)
            logger.error(
                "❌ [Report Delivery Failed] Chat: %s | Type: %s (%s) | Backoff %.0fs | Error: %s",
                chat_id,
                period.report_type,
                period.period_key,
                delay,
                exc,
                exc_info=True,
            )
            return False

    async def process_chat_once(
        self,
        chat: Any,
        cfg: ChatReportConfig,
        *,
        now_utc: datetime | None = None,
    ) -> int:
        """检查单个群组当前是否命中零点窗口并投递所有到期的日/周/月报。"""
        chat_id = int(chat.chat_id)
        if self._is_in_backoff(chat_id):
            return 0
        safe_tz = get_safe_zone_info(str(getattr(chat, "timezone", None) or "Asia/Shanghai")).key
        due_periods = evaluate_due_scheduled_reports(cfg, safe_tz, now_utc=now_utc)
        if not due_periods:
            return 0

        sent = 0
        for period in due_periods:
            if not self.running or self._is_in_backoff(chat_id):
                break
            if await self._deliver_one_period(chat, period):
                sent += 1
        return sent

    async def run_once(self, *, now_utc: datetime | None = None) -> int:
        """执行一轮全量开启定期报告群组的零点巡检，单群异常隔离不阻断其余群组。"""
        self._prune_expired_backoffs()
        ref_utc = now_utc or datetime.now(UTC)
        async with self.session_factory() as session:
            entries = await self.report_repo.list_enabled_chats(session)

        total_sent = 0
        for chat, cfg in entries:
            if not self.running:
                break
            try:
                total_sent += await self.process_chat_once(chat, cfg, now_utc=ref_utc)
            except Exception as exc:
                logger.error(
                    "❌ [ReportWorker Chat Error] Chat: %s | Error: %s",
                    getattr(chat, "chat_id", "?"),
                    exc,
                    exc_info=True,
                )
        return total_sent

    async def run(self) -> None:
        """常驻后台零点定期报告守护循环（支持 stop() 立即唤醒退出）。"""
        logger.info("ReportWorker background loop started (polling every %.1fs)", self.poll_interval)
        try:
            while self.running:
                try:
                    await self.run_once()
                except Exception as exc:
                    logger.error("❌ [ReportWorker Error]: %s", exc, exc_info=True)
                if await self._wait_or_stop(self.poll_interval):
                    break
        except asyncio.CancelledError:
            pass
