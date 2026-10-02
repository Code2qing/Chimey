"""管理员面板常量：时区预设、主动讨论模式、高级配置项定义。"""

import re

TZ_PRESETS = [
    "Asia/Shanghai",
    "UTC",
    "America/New_York",
    "Europe/London",
    "Asia/Tokyo",
]

PROACTIVE_MODES = {
    "all": "全部介入",
    "utility_only": "仅实用",
    "banter_only": "仅闲聊",
}

# 高级配置项：面板键名 -> (数据库字段名, 显示名, 输入提示)
ADVANCED_CONFIG_ITEMS: dict[str, tuple[str, str, str]] = {
    "cooldown_utility": (
        "proactive_cooldown_utility",
        "实用冷却",
        "请输入实用冷却秒数（整数，如 1800）",
    ),
    "cooldown_banter": (
        "proactive_cooldown_banter",
        "幽默冷却",
        "请输入幽默冷却秒数（整数，如 7200）",
    ),
    "min_message_gap": (
        "proactive_min_message_gap",
        "发言间隔",
        "请输入两次发言至少间隔的真人消息数（整数，如 20）",
    ),
    "max_daily_banter": (
        "proactive_max_daily_banter",
        "每日幽默上限",
        "请输入每日幽默插话上限次数（整数，如 3）",
    ),
    "quiet_hours": (
        "proactive_quiet_hours",
        "免打扰时段",
        "请输入免打扰时段 `HH:MM-HH:MM`（如 01:00-08:00），发送 “无” 则清除",
    ),
}

QUIET_HOURS_RE = re.compile(r"^\d{2}:\d{2}-\d{2}:\d{2}$")
