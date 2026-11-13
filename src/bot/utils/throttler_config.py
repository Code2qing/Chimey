"""Agent 问答流控默认常量、Lua 脚本、Redis Key 生成与群流控配置解析辅助函数。"""

from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from src.services.billing import DEFAULT_DAILY_CREDITS_LIMIT

# Agent 问答流控默认值（DB 未配置 / 群组无记录 / DB 不可用时的回退）
DEFAULT_MAX_CONCURRENCY = 2
DEFAULT_DAILY_LIMIT = DEFAULT_DAILY_CREDITS_LIMIT
DEFAULT_DAILY_QUESTION_LIMIT = 200
DEFAULT_USER_RATE_LIMIT_COUNT = 5
DEFAULT_USER_RATE_LIMIT_WINDOW = 600
DEFAULT_TIMEZONE = "Asia/Shanghai"
# 信号量 permit 与 In-flight 锁共用 TTL：单次问答（多轮迭代 + 推理模型）常超过 60s，
# 60s 会在请求中途过期、保护静默失效；先放宽到 300s 覆盖绝大多数问答，
# 代价是 worker 崩溃未释放时锁最长 5 分钟后才自动回收（fail-open 取舍）。
SEMAPHORE_TTL_SECONDS = 300

# Lua: 信号量占用（原子：清过期 permit → 计数 → 未满则占用）
_SEM_ACQUIRE_SCRIPT = """
-- tg-sem-acquire
redis.call('ZREMRANGEBYSCORE', KEYS[1], 0, ARGV[1])
local count = redis.call('ZCARD', KEYS[1])
if count < tonumber(ARGV[3]) then
    redis.call('ZADD', KEYS[1], ARGV[1] + ARGV[2], ARGV[4])
    redis.call('PEXPIRE', KEYS[1], ARGV[2] * 1000)
    return 1
end
return 0
"""

# Lua: 信号量释放
_SEM_RELEASE_SCRIPT = """
-- tg-sem-release
return redis.call('ZREM', KEYS[1], ARGV[1])
"""

# Lua: 用户级滑动窗口限流（原子：清过期 → 计数 → 仅放行时计数，被拒不计入）
_USER_RATE_ALLOW_SCRIPT = """
-- tg-user-rate-allow
redis.call('ZREMRANGEBYSCORE', KEYS[1], 0, ARGV[1] - ARGV[2])
local count = redis.call('ZCARD', KEYS[1])
if count < tonumber(ARGV[3]) then
    redis.call('ZADD', KEYS[1], ARGV[1], ARGV[4])
    redis.call('EXPIRE', KEYS[1], ARGV[2] + 10)
    return 1
end
return 0
"""

# Lua: 每日问答次数预占（原子：INCR → 每次刷新过期 → 超限回滚，被拒不计入）
_DAILY_COUNT_RESERVE_SCRIPT = """
-- tg-daily-count-reserve
local count = redis.call('INCR', KEYS[1])
redis.call('EXPIRE', KEYS[1], tonumber(ARGV[2]))
if count > tonumber(ARGV[1]) then
    redis.call('DECR', KEYS[1])
    return 0
end
return count
"""

# Lua: 用户 In-flight 互斥锁安全释放（仅当 value 匹配自己的 permit_token 时删除）
_INFLIGHT_RELEASE_SCRIPT = """
-- tg-inflight-release
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
else
    return 0
end
"""


def _sem_key(chat_id: int) -> str:
    return f"tg:sem:chat:{chat_id}"


def _user_rate_key(chat_id: int, user_id: int) -> str:
    return f"tg:ratelimit:{chat_id}:{user_id}"


def _inflight_key(chat_id: int, user_id: int) -> str:
    return f"tg:inflight:{chat_id}:{user_id}"


def _daily_count_key(chat_id: int, timezone_str: str) -> tuple[str, int]:
    """按群时区生成今日问答计数 key 与存活秒数（至次日零点 + 1 小时缓冲）。"""
    try:
        tz = ZoneInfo(timezone_str)
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        tz = ZoneInfo(DEFAULT_TIMEZONE)
    now_local = datetime.now(tz)
    next_midnight = (now_local + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    ttl = int((next_midnight - now_local).total_seconds()) + 3600
    return f"tg:dailycount:{chat_id}:{now_local:%Y%m%d}", ttl


def _default_flow_control() -> tuple[int, float, int, int, int, str]:
    """返回问答流控默认六元组"""
    return (
        DEFAULT_MAX_CONCURRENCY,
        DEFAULT_DAILY_LIMIT,
        DEFAULT_USER_RATE_LIMIT_COUNT,
        DEFAULT_USER_RATE_LIMIT_WINDOW,
        DEFAULT_DAILY_QUESTION_LIMIT,
        DEFAULT_TIMEZONE,
    )


def _extract_chat_flow_control(chat: Any) -> tuple[int, float, int, int, int, str]:
    """从 Chat 模型提取六元组流控配置（含群时区），缺失字段安全回退默认"""
    if chat is None:
        return _default_flow_control()
    max_c = getattr(chat, "agent_max_concurrency", None) or DEFAULT_MAX_CONCURRENCY
    daily = getattr(chat, "agent_daily_limit", None)
    if daily is None or not isinstance(daily, (int, float)):
        daily = DEFAULT_DAILY_LIMIT
    user_count = getattr(chat, "agent_user_rate_limit_count", None) or DEFAULT_USER_RATE_LIMIT_COUNT
    user_window = (
        getattr(chat, "agent_user_rate_limit_window", None) or DEFAULT_USER_RATE_LIMIT_WINDOW
    )
    q_limit = getattr(chat, "agent_daily_question_limit", None)
    if not isinstance(q_limit, int) or isinstance(q_limit, bool):
        q_limit = DEFAULT_DAILY_QUESTION_LIMIT
    tz = getattr(chat, "timezone", None)
    if not isinstance(tz, str) or not tz:
        tz = DEFAULT_TIMEZONE
    return (int(max_c), float(daily), int(user_count), int(user_window), int(q_limit), tz)
