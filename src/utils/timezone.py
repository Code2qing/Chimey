from datetime import UTC, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def get_safe_zone_info(timezone_str: str) -> ZoneInfo:
    """安全获取 ZoneInfo，解析异常时回退至 Asia/Shanghai"""
    try:
        return ZoneInfo(timezone_str)
    except (ZoneInfoNotFoundError, Exception):
        return ZoneInfo("Asia/Shanghai")


def parse_iso_with_chat_timezone(time_str: str, timezone_str: str) -> datetime:
    """强制时区感知解析 (Timezone Guard)：

    1. 若 LLM 传了带时区偏移的字符串（如 2026-09-17T00:00:00+08:00），直接按真实偏移解析；
    2. 若 LLM 漏传了时区偏移（朴素时间 2026-09-17T00:00:00），强制将其绑定为【本群所在时区】，
       严禁被数据库当成 UTC 处理，防止发生 8 小时查询区间严重平移！
    3. 统一转换为带有时区信息的 UTC Datetime 供底层数据库做绝对时间范围比对。
    """
    dt = datetime.fromisoformat(time_str)
    chat_tz = get_safe_zone_info(timezone_str)

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=chat_tz)

    return dt.astimezone(UTC)


def format_datetime_for_chat(dt: datetime, timezone_str: str) -> str:
    """将数据库取出的时间（UTC）本地化转换为群员视角的本地时间字符串展示"""
    chat_tz = get_safe_zone_info(timezone_str)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)

    local_dt = dt.astimezone(chat_tz)
    return local_dt.strftime("%Y-%m-%d %H:%M:%S")


def get_chat_today_start(
    timezone_str: str | None = "Asia/Shanghai",
    now: datetime | None = None,
) -> datetime:
    """获取群本地时区当日 00:00:00 的带时区 datetime"""
    tz = get_safe_zone_info(timezone_str or "Asia/Shanghai")
    base_now = now.astimezone(tz) if now is not None else datetime.now(tz)
    return base_now.replace(hour=0, minute=0, second=0, microsecond=0)
