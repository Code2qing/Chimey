"""Stage 0 + Stage 1 异步流式评估器：独立消费组拉取 Redis Stream，集中处理门禁、雷达与入队。"""

import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import redis.asyncio as aioredis

from src.bot.utils.chat_status import ChatProactiveSnapshot, get_chat_proactive_config
from src.config import settings
from src.db.session import SessionFactory
from src.services.global_config import get_global_config
from src.services.proactive.radar import ProactiveRadar
from src.services.proactive.state import ProactiveStateManager, is_in_quiet_hours

logger = logging.getLogger("memoflow.proactive.stream")


@dataclass(slots=True)
class _StreamMessageMeta:
    """从 Redis Stream 解码后的单条消息标量结构。"""

    chat_id: int
    message_id: int
    user_id: int
    speaker: str
    text: str
    reply_to_parent_id: int | None
    bot_id: int | None
    created_ts: float
    is_bot: bool
    is_self: bool
    media_type: str
    raw_fields: dict[str, Any]


def _decode_stream_fields(raw_fields: dict[Any, Any]) -> dict[str, str]:
    return {
        (k.decode("utf-8") if isinstance(k, bytes) else str(k)): (
            v.decode("utf-8") if isinstance(v, bytes) else str(v)
        )
        for k, v in raw_fields.items()
    }


def _parse_int_or_none(raw: Any) -> int | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        return None


def _parse_created_ts(raw_created_at: str | None) -> float:
    if not raw_created_at:
        return time.time()
    try:
        dt = datetime.fromisoformat(raw_created_at)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.timestamp()
    except ValueError:
        return time.time()


def _parse_stream_message(raw_fields: dict[Any, Any]) -> _StreamMessageMeta | None:
    fields = _decode_stream_fields(raw_fields)
    chat_id = _parse_int_or_none(fields.get("chat_id"))
    message_id = _parse_int_or_none(fields.get("message_id"))
    if chat_id is None or message_id is None:
        return None
    user_id = _parse_int_or_none(fields.get("user_id")) or 0
    speaker = (fields.get("full_name") or fields.get("username") or "群友").strip() or "群友"
    is_bot = fields.get("is_bot") in ("1", "true", "True")
    is_self = fields.get("is_self") in ("1", "true", "True")
    return _StreamMessageMeta(
        chat_id=chat_id,
        message_id=message_id,
        user_id=user_id,
        speaker=speaker,
        text=fields.get("text", ""),
        reply_to_parent_id=_parse_int_or_none(fields.get("reply_to_message_id")),
        bot_id=_parse_int_or_none(fields.get("bot_id")),
        created_ts=_parse_created_ts(fields.get("created_at")),
        is_bot=is_bot,
        is_self=is_self,
        media_type=fields.get("media_type") or "text",
        raw_fields=fields,
    )


class ProactiveStreamEvaluator:
    """消费 `tg:stream:messages` 统一执行 Stage 0 预门禁与 Stage 1 雷达扫描。"""

    def __init__(
        self,
        redis_client: aioredis.Redis,
        session_factory: SessionFactory,
        state_manager: ProactiveStateManager,
        radar: ProactiveRadar,
        stream_key: str = settings.REDIS_STREAM_KEY,
        group_name: str = "proactive_radar_group",
        consumer_name: str = "proactive_worker_1",
        max_message_age_seconds: float | None = None,
        context_window: int | None = None,
    ) -> None:
        self.redis = redis_client
        self.session_factory = session_factory
        self.state = state_manager
        self.radar = radar
        self.stream_key = stream_key
        self.group_name = group_name
        self.consumer_name = consumer_name
        self._max_message_age_override = (
            None if max_message_age_seconds is None else float(max_message_age_seconds)
        )
        self._context_window_override = (
            None if context_window is None else int(context_window)
        )
        self.running = True

    @property
    def max_message_age_seconds(self) -> float:
        if self._max_message_age_override is not None:
            return self._max_message_age_override
        return get_global_config().proactive_stream_max_age_seconds

    @property
    def context_window(self) -> int:
        if self._context_window_override is not None:
            return self._context_window_override
        return get_global_config().proactive_stage1_context_window

    async def setup_group(self) -> None:
        """创建从最新消息起始 (`$`) 的独立消费者组，避免重启或新建时重放历史消息。"""
        try:
            await self.redis.xgroup_create(
                self.stream_key, self.group_name, id="$", mkstream=True
            )
        except aioredis.ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise

    async def _resolve_allowed_tracks(
        self,
        chat_id: int,
        snap: ChatProactiveSnapshot,
    ) -> tuple[bool, bool]:
        """Stage 0 按轨道做只读预检，返回 `(allow_utility, allow_banter)`。"""
        allow_utility = False
        allow_banter = False
        if snap.proactive_mode in ("all", "utility_only"):
            allow_utility = await self.state.can_trigger_track(
                chat_id=chat_id,
                track="utility",
                cooldown_seconds=snap.cooldown_utility,
                min_message_gap=snap.min_message_gap,
                max_daily_banter=snap.max_daily_banter,
                timezone_str=snap.timezone,
            )
        if snap.proactive_mode in ("all", "banter_only"):
            allow_banter = await self.state.can_trigger_track(
                chat_id=chat_id,
                track="banter",
                cooldown_seconds=snap.cooldown_banter,
                min_message_gap=snap.min_message_gap,
                max_daily_banter=snap.max_daily_banter,
                timezone_str=snap.timezone,
            )
        return allow_utility, allow_banter

    async def _load_recent_context_if_needed(
        self, chat_id: int, allow_utility: bool
    ) -> list[str] | None:
        if not allow_utility or self.context_window <= 0:
            return None
        client = getattr(self.radar, "system_one_client", None)
        if not client or not client.is_configured:
            return None
        return await self.state.get_recent_context_messages(
            chat_id=chat_id, limit=self.context_window
        )

    async def _enqueue_match(
        self,
        meta: _StreamMessageMeta,
        snap: ChatProactiveSnapshot,
        scan_res: Any,
    ) -> bool:
        track = str(scan_res.track)
        claimed = await self.state.try_claim_pending(meta.chat_id, track, scan_res.delay_seconds)
        if not claimed:
            logger.debug("群组 %s 轨道 %s 已被并发占用防抖位，跳过重复入队", meta.chat_id, track)
            return False

        stage1_source = getattr(scan_res, "source", None)
        stage1_prob = getattr(scan_res, "score_prob", None)
        payload = {
            "bot_id": meta.bot_id or snap.bot_id,
            "chat_id": meta.chat_id,
            "message_id": meta.message_id,
            "user_id": meta.user_id,
            "speaker": meta.speaker,
            "text": meta.text,
            "reply_to_parent_id": meta.reply_to_parent_id,
            "track": track,
            "sub_type": scan_res.sub_type,
            "stage1_source": stage1_source,
            "stage1_prob": stage1_prob,
            "trigger_time": time.time(),
        }
        task_id = f"{meta.chat_id}:{meta.message_id}:{track}"
        try:
            await self.state.schedule_delayed_task(
                task_id=task_id,
                payload=payload,
                delay_seconds=scan_res.delay_seconds,
            )
        except Exception:
            await self.state.clear_pending(meta.chat_id, track)
            raise
        logger.info(
            "Stage 1 入队延迟复检 (chat=%s, message_id=%s, track=%s, source=%s, p1=%s, delay=%.1fs)",
            meta.chat_id,
            meta.message_id,
            track,
            stage1_source,
            f"{stage1_prob:.3f}" if stage1_prob is not None else "n/a",
            scan_res.delay_seconds,
        )
        return True

    async def _append_context_if_worthy(self, meta: _StreamMessageMeta) -> None:
        if self._is_stale_message(meta):
            return
        if not self.radar.is_eligible_stream_message(meta.raw_fields):
            return
        await self.state.append_recent_context_message(
            chat_id=meta.chat_id,
            speaker=meta.speaker,
            text=meta.text,
            max_items=max(6, self.context_window + 2),
        )

    def _is_stale_message(self, meta: _StreamMessageMeta) -> bool:
        if self.max_message_age_seconds <= 0:
            return False
        return (time.time() - meta.created_ts) > self.max_message_age_seconds

    async def evaluate_message(self, raw_fields: dict[Any, Any]) -> bool:
        """处理单条流消息：跳过过期积压、记录热度计数、执行 Stage 0 预门禁与 Stage 1 雷达扫描。"""
        meta = _parse_stream_message(raw_fields)
        if meta is None or meta.is_bot or meta.is_self or self._is_stale_message(meta):
            return False

        snap = await get_chat_proactive_config(
            self.redis, meta.chat_id, session_factory=self.session_factory
        )
        if not snap.is_active:
            return False

        await self.state.record_incoming_message(
            chat_id=meta.chat_id,
            message_id=meta.message_id,
            user_id=meta.user_id,
            is_bot=False,
            timestamp=meta.created_ts,
            velocity_window_seconds=snap.velocity_window_seconds,
        )

        triggered = False
        try:
            triggered = await self._run_stage0_and_stage1(meta, snap)
        finally:
            await self._append_context_if_worthy(meta)
        return triggered

    async def _run_stage0_and_stage1(
        self, meta: _StreamMessageMeta, snap: ChatProactiveSnapshot
    ) -> bool:
        if not snap.proactive_enabled or is_in_quiet_hours(snap.quiet_hours, snap.timezone):
            return False
        if not self.radar.is_eligible_stream_message(meta.raw_fields):
            return False

        allow_utility, allow_banter = await self._resolve_allowed_tracks(meta.chat_id, snap)
        if not allow_utility and not allow_banter:
            return False

        recent_context = await self._load_recent_context_if_needed(meta.chat_id, allow_utility)
        scan_res = await self.radar.scan(
            chat_id=meta.chat_id,
            message_id=meta.message_id,
            user_id=meta.user_id,
            text=meta.text,
            proactive_mode=snap.proactive_mode,
            allow_utility=allow_utility,
            allow_banter=allow_banter,
            recent_messages=recent_context,
            speaker=meta.speaker,
            utility_delay_seconds=snap.utility_delay_seconds,
            banter_delay_seconds=snap.banter_delay_seconds,
            velocity_window_seconds=snap.velocity_window_seconds,
            velocity_msg_threshold=snap.velocity_msg_threshold,
            velocity_user_threshold=snap.velocity_user_threshold,
        )
        if not scan_res.matched or not scan_res.track:
            return False

        return await self._enqueue_match(meta, snap, scan_res)

    async def _consume_batch(
        self,
        *,
        count: int = 50,
        block: int | None = 1000,
        stream_id: str = ">",
    ) -> tuple[int, int]:
        entries = await self.redis.xreadgroup(
            groupname=self.group_name,
            consumername=self.consumer_name,
            streams={self.stream_key: stream_id},
            count=count,
            block=block,
        )
        if not entries:
            return 0, 0

        fetched_count = 0
        triggered_count = 0
        for _, stream_messages in entries:
            if not stream_messages:
                continue
            msg_ids: list[Any] = []
            for msg_id, raw_fields in stream_messages:
                fetched_count += 1
                msg_ids.append(msg_id)
                try:
                    if await self.evaluate_message(raw_fields):
                        triggered_count += 1
                except Exception as exc:
                    logger.warning("ProactiveStreamEvaluator 处理消息异常 (%s): %s", msg_id, exc)
            if msg_ids:
                await self.redis.xack(self.stream_key, self.group_name, *msg_ids)
        return fetched_count, triggered_count

    async def consume_once(self, count: int = 50, block: int | None = 1000) -> int:
        """从 Redis Stream 拉取一批新消息完成 Stage 0+1 评估并 XACK，返回触发入队条数。"""
        _, triggered_count = await self._consume_batch(count=count, block=block, stream_id=">")
        return triggered_count

    async def drain_pending(self, count: int = 50) -> int:
        """启动或故障恢复时重放 PEL 中未 XACK 的消息，返回清理/重放消息条数。"""
        recovered = 0
        while self.running:
            fetched, _ = await self._consume_batch(count=count, block=None, stream_id="0")
            if fetched == 0:
                break
            recovered += fetched
        return recovered

    def stop(self) -> None:
        self.running = False
