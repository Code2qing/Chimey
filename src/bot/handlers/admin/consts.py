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

# 按群 LLM 配置项：面板键名 -> (显示名, 输入提示)
# 主配置 model/api_key/api_base 整套必填；视觉为可选子集（vision_model 为空 = 继承全局）
LLM_CONFIG_FIELDS: dict[str, tuple[str, str]] = {
    "model": (
        "主模型",
        "请输入模型名，如 `openai/deepseek-chat`（必填）",
    ),
    "api_key": (
        "API Key",
        "请输入该群专用的 API Key（必填；私聊发送，发送后自动删除该消息，面板仅显示掩码）",
    ),
    "api_base": (
        "API Base",
        "请输入兼容 OpenAI 协议的地址，如 `https://api.deepseek.com/v1`（必填）",
    ),
    "reasoning_effort": (
        "思考等级",
        "请输入 `low` / `medium` / `high`，发送 `-` 则关闭（选填）",
    ),
    "vision_mode": (
        "视觉模式",
        "请输入 `auto` / `direct` / `adapter`，发送 `-` 则恢复 auto（选填）。\n"
        "`direct` 可单独设置：强制主模型直接看图（请确认主模型支持多模态）；\n"
        "`adapter` 需要配合视觉三件套使用",
    ),
    "vision_model": (
        "视觉模型",
        "留空=视觉继承全局；一旦填写则视觉 Key/Base 必填（选填，发送 `-` 清除）",
    ),
    "vision_api_key": (
        "视觉 Key",
        "留空=视觉继承全局（选填，发送 `-` 清除；私聊发送后自动删除该消息）",
    ),
    "vision_api_base": (
        "视觉 Base",
        "视觉已配置时必填；留空=视觉继承全局（选填，发送 `-` 清除）",
    ),
    "vision_timeout": (
        "视觉超时(秒)",
        "请输入正数，留空=30（选填，发送 `-` 恢复默认）",
    ),
    "scorer_model": (
        "打分模型",
        "留空=继承（全局 PROACTIVE_LLM_MODEL → 本群主模型）；一旦填写则打分 Key/Base 必填（选填，发送 `-` 清除）",
    ),
    "scorer_api_key": (
        "打分 Key",
        "留空=继承（选填，发送 `-` 清除；私聊发送后自动删除该消息）",
    ),
    "scorer_api_base": (
        "打分 Base",
        "留空=继承（选填，发送 `-` 清除）",
    ),
    "scorer_reasoning_effort": (
        "打分思考等级",
        "请输入 `low` / `medium` / `high`，发送 `-` 则关闭（选填）",
    ),
}

# Agent 问答流控配置项：面板键名 -> (数据库字段名, 显示名, 输入提示)
AGENT_FLOW_CONTROL_ITEMS: dict[str, tuple[str, str, str]] = {
    "max_concurrency": (
        "agent_max_concurrency",
        "并发问答数",
        "请输入该群同时进行的问答上限（整数，至少为 1，默认 2）",
    ),
    "daily_limit": (
        "agent_daily_limit",
        "24h 问答上限",
        "请输入该群 24 小时内问答上限次数（整数，默认 60；填 0 则禁用本群问答）",
    ),
    "user_rate_limit_count": (
        "agent_user_rate_limit_count",
        "个人频次上限",
        "请输入单人时间窗口内最多提问次数（整数，至少为 1，默认 5）",
    ),
    "user_rate_limit_window": (
        "agent_user_rate_limit_window",
        "个人时间窗口(秒)",
        "请输入单人流控滑动时间窗口秒数（整数，至少为 1，默认 600）",
    ),
}
