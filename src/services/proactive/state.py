import json
import logging
import time
from datetime import datetime
from datetime import time as dt_time
from typing import Any

import redis.asyncio as aioredis

from src.utils.timezone import get_safe_zone_info

logger = logging.getLogger("memoflow.proactive.state")

LUA_POP_DUE_TASKS = """
local queue_key = KEYS[1]
local now_ts = tonumber(ARGV[1])
local limit = tonumber(ARGV[2])

local task_ids = redis.call('zrangebyscore', queue_key, '-inf', now_ts, 'LIMIT', 0, limit)
if #task_ids == 0 then
    return {}
end

redis.call('zrem', queue_key, unpack(task_ids))
return task_ids
"""


def is_in_quiet_hours(
    quiet_hours_str: str | None,
    timezone_str: str = "Asia/Shanghai",
    now: datetime | None = None,
) -> bool:
    """检查当前时间是否位于群配置的免打扰静默时段 (例如 '01:00-08:00' 或跨午夜 '23:00-07:00')"""
    if not quiet_hours_str or "-" not in quiet_hours_str:
        return False

    parts = quiet_hours_str.strip().split("-", 1)
    if len(parts) != 2:
        return False

    try:
        sh, sm = map(int, parts[0].strip().split(":"))
        eh, em = map(int, parts[1].strip().split(":"))
        start_t = dt_time(sh, sm)
        end_t = dt_time(eh, em)
    except Exception:
        logger.warning("解析 quiet_hours 格式失败: %s", quiet_hours_str)
        return False

    chat_tz = get_safe_zone_info(timezone_str)
    if now is None:
        now = datetime.now(chat_tz)
    elif now.tzinfo is None:
        now = now.replace(tzinfo=chat_tz)
    else:
        now = now.astimezone(chat_tz)

    current_t = now.time()

    if start_t <= end_t:
        return start_t <= current_t < end_t
    else:
        # 跨午夜区间 (如 23:00 - 07:00)
        return current_t >= start_t or current_t < end_t


class ProactiveStateManager:
    """管理主动讨论的状态、滑动窗口热度、冷却时间与延迟任务调度"""

    DELAYED_QUEUE_KEY = "tg:proactive:delayed_queue"

    # 门禁占位持有时长（秒）：仅覆盖"门禁通过 → 成功介入落 last_intervention
    # 时间戳"的在途窗口。成功介入后由 last_intervention 时间戳接管拦截；
    # 中途失败（无发送方、LLM 失败等）则占位 300 秒后自动过期放行，与被拒
    # 退避（300 秒）同量级，不把失败任务的拦截延长到整段冷却时长。
    GATE_HOLD_SECONDS = 300

    def __init__(self, redis_client: aioredis.Redis):
        self.redis = redis_client

    async def record_incoming_message(
        self,
        chat_id: int,
        message_id: int,
        user_id: int,
        is_bot: bool = False,
        timestamp: float | None = None,
        velocity_window_seconds: int = 120,
    ) -> int:
        """记录群内新消息：更新热度滑动窗口 (ZSet) 并累加自上次发言以来的消息计数器 (仅统计真人消息)"""
        counter_key = f"tg:proactive:msg_counter:{chat_id}"
        if is_bot:
            # 机器人发言不计入群热度与发言间隔计数器
            val = await self.redis.get(counter_key)
            return int(val) if val else 0

        ts = timestamp or time.time()
        velocity_key = f"tg:proactive:velocity:{chat_id}"

        # 成员格式: "{message_id}:{user_id}" 方便后续解析独立用户数
        member = f"{message_id}:{user_id}"
        retention_seconds = max(300, int(velocity_window_seconds))

        pipe = self.redis.pipeline()
        pipe.zadd(velocity_key, {member: ts})
        # 动态按群热度窗口保留足够的历史数据（至少保留 5 分钟）
        pipe.zremrangebyscore(velocity_key, "-inf", ts - retention_seconds)
        pipe.expire(velocity_key, retention_seconds + 60)
        pipe.incr(counter_key)
        pipe.expire(counter_key, 86400 * 2)
        results = await pipe.execute()

        # 返回当前累加消息数
        return int(results[3])

    async def get_recent_velocity_stats(
        self,
        chat_id: int,
        window_seconds: int = 120,
        now_ts: float | None = None,
    ) -> tuple[int, int]:
        """获取滑动窗口热度指标：返回 (消息总数, 参与的不重复用户数)"""
        ts = now_ts or time.time()
        velocity_key = f"tg:proactive:velocity:{chat_id}"

        members = await self.redis.zrangebyscore(
            velocity_key,
            min=ts - window_seconds,
            max="+inf",
        )
        if not members:
            return 0, 0

        msg_count = len(members)
        unique_users: set[int] = set()
        for m in members:
            val = m.decode("utf-8") if isinstance(m, bytes) else str(m)
            if ":" in val:
                try:
                    uid = int(val.split(":", 1)[1])
                    unique_users.add(uid)
                except ValueError:
                    pass
        return msg_count, len(unique_users)

    async def is_in_penalty(self, chat_id: int) -> bool:
        """检查群组是否处于负反馈静默惩罚期中"""
        penalty_key = f"tg:proactive:penalty:{chat_id}"
        return bool(await self.redis.exists(penalty_key))

    async def set_penalty(self, chat_id: int, penalty_seconds: int = 14400) -> None:
        """对群组施加负反馈惩罚静默期 (默认 4 小时 = 14400 秒)"""
        penalty_key = f"tg:proactive:penalty:{chat_id}"
        await self.redis.set(penalty_key, "1", ex=penalty_seconds)
        logger.warning("群组 %s 触发负反馈惩罚静默，持续 %d 秒", chat_id, penalty_seconds)

    async def record_negative_feedback(
        self,
        chat_id: int,
        window_seconds: int = 7 * 86400,
        now_ts: float | None = None,
    ) -> int:
        """记录一次负反馈并返回过去滑动窗口期内（默认 7 天）的有效负反馈总次数 (支持自然衰减过期)"""
        ts = now_ts or time.time()
        neg_key = f"tg:proactive:neg_feedbacks:{chat_id}"
        # 成员格式为毫秒时间戳字符串，确保唯一性
        member = f"{int(ts * 1000)}"

        pipe = self.redis.pipeline()
        # 清理 window_seconds 之前的历史负反馈
        pipe.zremrangebyscore(neg_key, "-inf", ts - window_seconds)
        pipe.zadd(neg_key, {member: ts})
        pipe.zcard(neg_key)
        pipe.expire(neg_key, window_seconds + 86400)
        results = await pipe.execute()
        return int(results[2])

    async def clear_penalty_and_negative_feedbacks(self, chat_id: int) -> None:
        """解除惩罚静默并清空负反馈滑动窗口数据 (供管理员重置或重新启用时调用)"""
        penalty_key = f"tg:proactive:penalty:{chat_id}"
        neg_key = f"tg:proactive:neg_feedbacks:{chat_id}"
        pipe = self.redis.pipeline()
        pipe.delete(penalty_key)
        pipe.delete(neg_key)
        await pipe.execute()
        logger.info("群组 %s 已清空负反馈历史并解除静默惩罚", chat_id)

    async def _passes_read_only_gates(
        self,
        chat_id: int,
        track: str,
        cooldown_seconds: int,
        min_message_gap: int = 20,
        max_daily_banter: int = 3,
        timezone_str: str = "Asia/Shanghai",
    ) -> bool:
        """只读门禁检查（惩罚、冷却、退避冷静期、消息密度、幽默日限额），不占用互斥锁。"""
        # 1. 惩罚检查
        if await self.is_in_penalty(chat_id):
            logger.debug("群组 %s 处于负反馈惩罚静默期，拦截主动交互", chat_id)
            return False

        # 2. 冷却检查 (基于时间戳比对，修改冷却配置后即时生效)
        in_cooldown, remaining = await self.is_in_cooldown(chat_id, track, cooldown_seconds)
        if in_cooldown:
            logger.debug(
                "群组 %s 轨道 %s 处于冷却中 (剩余 %ds / 门槛 %ds)，拦截主动交互",
                chat_id, track, remaining, cooldown_seconds
            )
            return False

        # 3. 退避冷静期检查（意图决策被拒与主 LLM 生成失败共用同一键）
        rejection_key = f"tg:proactive:rejection:{chat_id}:{track}"
        if await self.redis.exists(rejection_key):
            logger.debug("群组 %s 轨道 %s 处于退避冷静期 (key: %s)，跳过本轮处理", chat_id, track, rejection_key)
            return False

        # 4. 消息密度检查
        counter_key = f"tg:proactive:msg_counter:{chat_id}"
        msg_count_raw = await self.redis.get(counter_key)
        msg_count = int(msg_count_raw) if msg_count_raw else 0
        if msg_count < min_message_gap:
            logger.debug(
                "群组 %s 轨道 %s 发言间隔未达标: 当前真实消息仅 %d 条 (需满足至少 %d 条)",
                chat_id, track, msg_count, min_message_gap
            )
            return False

        # 5. 幽默模式本地时区单日次数检查 (确保在群本地时间的午夜 00:00 归零)
        if track == "banter":
            chat_tz = get_safe_zone_info(timezone_str)
            today_str = datetime.now(chat_tz).strftime("%Y%m%d")
            daily_key = f"tg:proactive:daily_banter:{chat_id}:{today_str}"
            daily_raw = await self.redis.get(daily_key)
            daily_count = int(daily_raw) if daily_raw else 0
            if daily_count >= max_daily_banter:
                logger.debug(
                    "群组 %s 今日幽默插话已达上限: %d/%d 次 (时区: %s, 日期: %s)",
                    chat_id, daily_count, max_daily_banter, timezone_str, today_str
                )
                return False

        return True

    async def can_trigger_track(
        self,
        chat_id: int,
        track: str,
        cooldown_seconds: int,
        min_message_gap: int = 20,
        max_daily_banter: int = 3,
        timezone_str: str = "Asia/Shanghai",
    ) -> bool:
        """Stage 0 只读预门禁：在进入 Stage 1 扫描前过滤冷却、防抖与在途占位，避免空耗模型调用。"""
        if await self.is_pending(chat_id, track):
            logger.debug("群组 %s 轨道 %s 已有待评估防抖任务，跳过重复扫描", chat_id, track)
            return False
        if await self.redis.exists(f"tg:proactive:gate:{chat_id}:{track}"):
            return False
        return await self._passes_read_only_gates(
            chat_id=chat_id,
            track=track,
            cooldown_seconds=cooldown_seconds,
            min_message_gap=min_message_gap,
            max_daily_banter=max_daily_banter,
            timezone_str=timezone_str,
        )

    async def check_cooldown_and_gate(
        self,
        chat_id: int,
        track: str,
        cooldown_seconds: int,
        min_message_gap: int = 20,
        max_daily_banter: int = 3,
        timezone_str: str = "Asia/Shanghai",
    ) -> bool:
        """Stage 2/3 执行前最终门禁并原子占用在途互斥锁。"""
        passed = await self._passes_read_only_gates(
            chat_id=chat_id,
            track=track,
            cooldown_seconds=cooldown_seconds,
            min_message_gap=min_message_gap,
            max_daily_banter=max_daily_banter,
            timezone_str=timezone_str,
        )
        if not passed:
            return False

        # 全部检查通过后用 SET NX 原子占位（与冷却/退避键正交，fail-closed）
        gate_key = f"tg:proactive:gate:{chat_id}:{track}"
        try:
            held = await self.redis.set(gate_key, "1", ex=self.GATE_HOLD_SECONDS, nx=True)
        except Exception as exc:
            logger.warning("群组 %s 轨道 %s 门禁占位失败，拦截主动交互: %s", chat_id, track, exc)
            return False
        if not held:
            logger.info("群组 %s 轨道 %s 已有在途介入任务占位 (key: %s)，拦截重复介入", chat_id, track, gate_key)
            return False

        return True

    async def is_in_cooldown(
        self,
        chat_id: int,
        track: str,
        cooldown_seconds: int,
        now_ts: float | None = None,
    ) -> tuple[bool, int]:
        """检查群组某轨道是否处于冷却中 (基于时间戳比对，修改冷却配置后即时生效)

        Returns:
            (in_cooldown, remaining_seconds)
        """
        key = f"tg:proactive:last_intervention:{chat_id}:{track}"
        raw = await self.redis.get(key)
        if not raw:
            return False, 0
        try:
            last_ts = float(raw)
        except (ValueError, TypeError):
            return False, 0

        current = now_ts or time.time()
        elapsed = current - last_ts
        if elapsed < cooldown_seconds:
            remaining = int(cooldown_seconds - elapsed)
            return True, remaining
        return False, 0

    async def set_intervention_cooldown(
        self,
        chat_id: int,
        track: str,
        cooldown_seconds: int,
        timezone_str: str = "Asia/Shanghai",
        now_ts: float | None = None,
    ) -> None:
        """介入成功后，记录最新发言时间戳并重置群消息计数器"""
        timestamp_key = f"tg:proactive:last_intervention:{chat_id}:{track}"
        counter_key = f"tg:proactive:msg_counter:{chat_id}"
        current = now_ts or time.time()
        # 保留最大过期时间（7天），防止无用键永久堆积
        expire_ttl = max(cooldown_seconds * 2, 7 * 86400)

        pipe = self.redis.pipeline()
        pipe.set(timestamp_key, str(current), ex=expire_ttl)
        pipe.set(counter_key, 0)

        if track == "banter":
            chat_tz = get_safe_zone_info(timezone_str)
            today_str = datetime.now(chat_tz).strftime("%Y%m%d")
            daily_key = f"tg:proactive:daily_banter:{chat_id}:{today_str}"
            pipe.incr(daily_key)
            pipe.expire(daily_key, 86400 * 2)

        await pipe.execute()

    async def set_rejection_cooldown(
        self,
        chat_id: int,
        track: str,
        cooldown_seconds: int = 300,
    ) -> None:
        """意图决策被拒绝或判定保持沉默后，设置短时退避冷静期，避免热聊时不适合介入时频繁空转调用 LLM"""
        rejection_key = f"tg:proactive:rejection:{chat_id}:{track}"
        if cooldown_seconds <= 0:
            await self.redis.delete(rejection_key)
            return
        await self.redis.set(rejection_key, "1", ex=cooldown_seconds)
        logger.info(
            "群组 %s 轨道 %s 意图决策未通过，已设置被拒退避冷静期 %ds (key: %s)",
            chat_id, track, cooldown_seconds, rejection_key
        )

    async def set_llm_failure_cooldown(
        self,
        chat_id: int,
        track: str,
        cooldown_seconds: int = 300,
    ) -> None:
        """主 LLM 生成异常后设置退避：与被拒退避共用同一拦截键（资格检查在任务执行前据此拦截），
        避免上游故障/限流期间每次触发都空烧打分与生成调用"""
        rejection_key = f"tg:proactive:rejection:{chat_id}:{track}"
        if cooldown_seconds <= 0:
            await self.redis.delete(rejection_key)
            return
        await self.redis.set(rejection_key, "1", ex=cooldown_seconds)
        logger.info(
            "群组 %s 轨道 %s 主 LLM 生成失败，已设置失败退避冷静期 %ds (key: %s)",
            chat_id, track, cooldown_seconds, rejection_key
        )

    async def schedule_delayed_task(
        self,
        task_id: str,
        payload: dict[str, Any],
        delay_seconds: float,
    ) -> None:
        """注册迟滞防抢延迟任务到 Redis ZSet"""
        now_ts = time.time()
        execute_at = now_ts + delay_seconds
        task_data_key = f"tg:proactive:task:{task_id}"

        pipe = self.redis.pipeline()
        pipe.set(task_data_key, json.dumps(payload, ensure_ascii=False), ex=int(delay_seconds) + 300)
        pipe.zadd(self.DELAYED_QUEUE_KEY, {task_id: execute_at})
        await pipe.execute()
        logger.info("已注册延迟主动交互任务 %s, 预计 %.1fs 后唤醒", task_id, delay_seconds)

    async def pop_due_tasks(
        self,
        limit: int = 10,
        now_ts: float | None = None,
    ) -> list[dict[str, Any]]:
        """原子级拉取已到期的延迟任务列表"""
        current_ts = now_ts or time.time()
        task_ids: list[Any] = await self.redis.eval(
            LUA_POP_DUE_TASKS,
            1,
            self.DELAYED_QUEUE_KEY,
            current_ts,
            limit,
        )
        if not task_ids:
            return []

        results: list[dict[str, Any]] = []
        for tid in task_ids:
            task_id_str = tid.decode("utf-8") if isinstance(tid, bytes) else str(tid)
            task_data_key = f"tg:proactive:task:{task_id_str}"
            raw = await self.redis.get(task_data_key)
            if raw:
                try:
                    payload = json.loads(raw)
                    payload["task_id"] = task_id_str
                    results.append(payload)
                except Exception:
                    logger.warning("解析任务 payload 失败: %s", task_id_str)
                await self.redis.delete(task_data_key)

        return results

    async def cancel_task(self, task_id: str) -> None:
        """显式取消某个延迟任务"""
        pipe = self.redis.pipeline()
        pipe.zrem(self.DELAYED_QUEUE_KEY, task_id)
        pipe.delete(f"tg:proactive:task:{task_id}")
        await pipe.execute()

    async def is_pending(self, chat_id: int, track: str = "utility") -> bool:
        """检查群组某轨道当前是否已有在途待评防抖标记。"""
        return bool(await self.redis.exists(f"tg:proactive:pending:{chat_id}:{track}"))

    async def try_claim_pending(self, chat_id: int, track: str, ttl_seconds: float) -> bool:
        """使用 SET NX 原子抢占某轨道延迟防抖标记（已存在则返回 False）。"""
        ttl = max(1, int(ttl_seconds))
        return bool(await self.redis.set(f"tg:proactive:pending:{chat_id}:{track}", "1", ex=ttl, nx=True))

    async def is_utility_pending(self, chat_id: int) -> bool:
        return await self.is_pending(chat_id, "utility")

    async def mark_utility_pending(self, chat_id: int, ttl_seconds: float) -> None:
        ttl = max(1, int(ttl_seconds))
        await self.redis.set(f"tg:proactive:pending:{chat_id}:utility", "1", ex=ttl)

    async def clear_pending(self, chat_id: int, track: str = "utility") -> None:
        await self.redis.delete(f"tg:proactive:pending:{chat_id}:{track}")

    async def clear_utility_pending(self, chat_id: int) -> None:
        await self.clear_pending(chat_id, "utility")

    async def append_recent_context_message(
        self,
        chat_id: int,
        speaker: str,
        text: str,
        max_items: int = 6,
    ) -> None:
        """向 Redis 轻量环形缓冲写入最近真人文本，供 Stage 1 System-One 评估借用上文。"""
        cleaned = text.strip()
        if not cleaned or max_items <= 0:
            return
        key = f"tg:proactive:ctx:{chat_id}"
        entry = f"{speaker}: {cleaned[:240]}"
        pipe = self.redis.pipeline()
        pipe.lpush(key, entry)
        pipe.ltrim(key, 0, max_items - 1)
        pipe.expire(key, 3600)
        await pipe.execute()

    async def get_recent_context_messages(self, chat_id: int, limit: int = 4) -> list[str]:
        """读取群组最近几条真人消息（按从旧到新顺序返回）。"""
        if limit <= 0:
            return []
        raw_items = await self.redis.lrange(f"tg:proactive:ctx:{chat_id}", 0, limit - 1)
        if not raw_items:
            return []
        decoded = [
            item.decode("utf-8") if isinstance(item, bytes) else str(item)
            for item in raw_items
        ]
        decoded.reverse()
        return decoded
