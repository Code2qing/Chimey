"""群主动讨论配置快照模型、默认常量与防御性缓存反序列化。"""

import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

DEFAULT_PROACTIVE_COOLDOWN_UTILITY = 1800
DEFAULT_PROACTIVE_COOLDOWN_BANTER = 7200
DEFAULT_PROACTIVE_MIN_MESSAGE_GAP = 20
DEFAULT_PROACTIVE_MAX_DAILY_BANTER = 3
DEFAULT_PROACTIVE_VELOCITY_WINDOW_SECONDS = 120
DEFAULT_PROACTIVE_VELOCITY_MSG_THRESHOLD = 20
DEFAULT_PROACTIVE_VELOCITY_USER_THRESHOLD = 3
DEFAULT_PROACTIVE_UTILITY_DELAY_SECONDS = 60.0
DEFAULT_PROACTIVE_BANTER_DELAY_SECONDS = 10.0

_INVALID = object()

_ORM_ATTR_MAP = {
    "cooldown_utility": "proactive_cooldown_utility",
    "cooldown_banter": "proactive_cooldown_banter",
    "min_message_gap": "proactive_min_message_gap",
    "max_daily_banter": "proactive_max_daily_banter",
    "velocity_window_seconds": "proactive_velocity_window_seconds",
    "velocity_msg_threshold": "proactive_velocity_msg_threshold",
    "velocity_user_threshold": "proactive_velocity_user_threshold",
    "utility_delay_seconds": "proactive_utility_delay_seconds",
    "banter_delay_seconds": "proactive_banter_delay_seconds",
    "quiet_hours": "proactive_quiet_hours",
}

_INT_CACHE_SPECS = (
    ("cooldown_utility", DEFAULT_PROACTIVE_COOLDOWN_UTILITY),
    ("cooldown_banter", DEFAULT_PROACTIVE_COOLDOWN_BANTER),
    ("min_message_gap", DEFAULT_PROACTIVE_MIN_MESSAGE_GAP),
    ("max_daily_banter", DEFAULT_PROACTIVE_MAX_DAILY_BANTER),
    ("velocity_window_seconds", DEFAULT_PROACTIVE_VELOCITY_WINDOW_SECONDS),
    ("velocity_msg_threshold", DEFAULT_PROACTIVE_VELOCITY_MSG_THRESHOLD),
    ("velocity_user_threshold", DEFAULT_PROACTIVE_VELOCITY_USER_THRESHOLD),
)

_FLOAT_CACHE_SPECS = (
    ("utility_delay_seconds", DEFAULT_PROACTIVE_UTILITY_DELAY_SECONDS),
    ("banter_delay_seconds", DEFAULT_PROACTIVE_BANTER_DELAY_SECONDS),
)


def _strict_cached_int(raw: dict[str, Any], key: str, default: int) -> int | object:
    if key not in raw:
        return default
    val = raw[key]
    if val is None or isinstance(val, bool):
        return _INVALID
    try:
        return int(val)
    except (TypeError, ValueError):
        return _INVALID


def _strict_cached_float(raw: dict[str, Any], key: str, default: float) -> float | object:
    if key not in raw:
        return default
    val = raw[key]
    if val is None or isinstance(val, bool):
        return _INVALID
    try:
        f_val = float(val)
    except (TypeError, ValueError):
        return _INVALID
    return f_val if math.isfinite(f_val) else _INVALID


def _coerce_int(raw: Any, default: int) -> int:
    if raw is None or isinstance(raw, bool):
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


def _coerce_float(raw: Any, default: float) -> float:
    if raw is None or isinstance(raw, bool):
        return default
    try:
        f_val = float(raw)
    except (TypeError, ValueError):
        return default
    return f_val if math.isfinite(f_val) else default


@dataclass(slots=True)
class ChatProactiveSnapshot:
    """群主动讨论配置快照（用于 Stage 0/1/2 Redis 缓存预检与按群频控，避免每条群消息查 DB）。"""

    is_active: bool = False
    proactive_enabled: bool = False
    proactive_mode: str = "all"
    cooldown_utility: int = DEFAULT_PROACTIVE_COOLDOWN_UTILITY
    cooldown_banter: int = DEFAULT_PROACTIVE_COOLDOWN_BANTER
    min_message_gap: int = DEFAULT_PROACTIVE_MIN_MESSAGE_GAP
    max_daily_banter: int = DEFAULT_PROACTIVE_MAX_DAILY_BANTER
    velocity_window_seconds: int = DEFAULT_PROACTIVE_VELOCITY_WINDOW_SECONDS
    velocity_msg_threshold: int = DEFAULT_PROACTIVE_VELOCITY_MSG_THRESHOLD
    velocity_user_threshold: int = DEFAULT_PROACTIVE_VELOCITY_USER_THRESHOLD
    utility_delay_seconds: float = DEFAULT_PROACTIVE_UTILITY_DELAY_SECONDS
    banter_delay_seconds: float = DEFAULT_PROACTIVE_BANTER_DELAY_SECONDS
    quiet_hours: str | None = "01:00-08:00"
    timezone: str = "Asia/Shanghai"
    language: str | None = None
    bot_id: int | None = None

    @classmethod
    def _from_getter(
        cls,
        get_val: Callable[[str], Any],
        *,
        is_active: bool,
        proactive_enabled: bool,
    ) -> "ChatProactiveSnapshot":
        raw_bot = get_val("bot_id")
        bot_id = raw_bot if isinstance(raw_bot, int) and not isinstance(raw_bot, bool) else None
        raw_quiet = get_val("quiet_hours")
        quiet_hours = raw_quiet if isinstance(raw_quiet, str) else None
        raw_lang = get_val("language")
        language = raw_lang.strip() if isinstance(raw_lang, str) and raw_lang.strip() else None
        return cls(
            is_active=is_active,
            proactive_enabled=proactive_enabled,
            proactive_mode=str(get_val("proactive_mode") or "all"),
            cooldown_utility=_coerce_int(get_val("cooldown_utility"), DEFAULT_PROACTIVE_COOLDOWN_UTILITY),
            cooldown_banter=_coerce_int(get_val("cooldown_banter"), DEFAULT_PROACTIVE_COOLDOWN_BANTER),
            min_message_gap=_coerce_int(get_val("min_message_gap"), DEFAULT_PROACTIVE_MIN_MESSAGE_GAP),
            max_daily_banter=_coerce_int(get_val("max_daily_banter"), DEFAULT_PROACTIVE_MAX_DAILY_BANTER),
            velocity_window_seconds=_coerce_int(
                get_val("velocity_window_seconds"), DEFAULT_PROACTIVE_VELOCITY_WINDOW_SECONDS
            ),
            velocity_msg_threshold=_coerce_int(
                get_val("velocity_msg_threshold"), DEFAULT_PROACTIVE_VELOCITY_MSG_THRESHOLD
            ),
            velocity_user_threshold=_coerce_int(
                get_val("velocity_user_threshold"), DEFAULT_PROACTIVE_VELOCITY_USER_THRESHOLD
            ),
            utility_delay_seconds=_coerce_float(
                get_val("utility_delay_seconds"), DEFAULT_PROACTIVE_UTILITY_DELAY_SECONDS
            ),
            banter_delay_seconds=_coerce_float(
                get_val("banter_delay_seconds"), DEFAULT_PROACTIVE_BANTER_DELAY_SECONDS
            ),
            quiet_hours=quiet_hours,
            timezone=str(get_val("timezone") or "Asia/Shanghai"),
            language=language,
            bot_id=bot_id,
        )

    @classmethod
    def from_chat(cls, chat: Any) -> "ChatProactiveSnapshot":
        """从 ORM Chat 提取标量配置快照。"""
        if chat is None:
            return cls()
        return cls._from_getter(
            lambda key: getattr(chat, _ORM_ATTR_MAP.get(key, key), None),
            is_active=bool(getattr(chat, "is_active", False)),
            proactive_enabled=bool(getattr(chat, "proactive_enabled", False)),
        )

    @classmethod
    def from_cached_dict(cls, raw: Any) -> "ChatProactiveSnapshot | None":
        """防御性反序列化 Redis 缓存字典：缺失旧字段补默认；关键字段缺失或数值损坏返回 None 触发 DB 回源。"""
        if not isinstance(raw, dict):
            return None
        if not isinstance(raw.get("is_active"), bool) or not isinstance(
            raw.get("proactive_enabled"), bool
        ):
            return None
        parsed: dict[str, Any] = dict(raw)
        for key, default in _INT_CACHE_SPECS:
            val = _strict_cached_int(raw, key, default)
            if val is _INVALID:
                return None
            parsed[key] = val
        for key, default in _FLOAT_CACHE_SPECS:
            val = _strict_cached_float(raw, key, default)
            if val is _INVALID:
                return None
            parsed[key] = val
        return cls._from_getter(
            parsed.get,
            is_active=raw["is_active"],
            proactive_enabled=raw["proactive_enabled"],
        )
