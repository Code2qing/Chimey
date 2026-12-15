"""管理员面板常量：时区预设、主动讨论模式、流控配置项、供应商与模型输入提示定义。"""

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
    "velocity_window": (
        "proactive_velocity_window_seconds",
        "热度窗口",
        "请输入热度统计滑动窗口秒数（整数，至少 10，默认 120）",
    ),
    "velocity_msgs": (
        "proactive_velocity_msg_threshold",
        "热度消息数",
        "请输入触发热聊的最少消息条数（整数，至少 1，默认 20）",
    ),
    "velocity_users": (
        "proactive_velocity_user_threshold",
        "热度人数",
        "请输入触发热聊的最少发言人数（整数，至少 1，默认 3）",
    ),
    "utility_delay": (
        "proactive_utility_delay_seconds",
        "实用延迟",
        "请输入实用求助迟滞等待秒数（非负数字，默认 60）",
    ),
    "banter_delay": (
        "proactive_banter_delay_seconds",
        "幽默延迟",
        "请输入幽默插话迟滞等待秒数（非负数字，默认 10）",
    ),
    "quiet_hours": (
        "proactive_quiet_hours",
        "免打扰时段",
        "请输入免打扰时段 <code>HH:MM-HH:MM</code>（如 01:00-08:00），发送 “无” 则清除",
    ),
}

QUIET_HOURS_RE = re.compile(r"^\d{2}:\d{2}-\d{2}:\d{2}$")

# 角色槽位名称映射
LLM_SLOT_LABELS: dict[str, str] = {
    "main": "主问答模型",
    "scorer": "意愿打分模型",
    "vision": "视觉转写模型",
}

# 供应商与模型管理面板的文本输入提示：键名 -> (显示名, 输入提示)
LLM_HUB_INPUT_FIELDS: dict[str, tuple[str, str]] = {
    "add_provider_preset": (
        "按预设新增模型供应商",
        "请直接发送 API Key（或第 1 行自定义名称、第 2 行 API Key，发送后原消息将自动撤回）：",
    ),
    "add_provider": (
        "新增模型供应商",
        "请按 <b>3 行</b> 发送供应商信息（包含 Key，发送后本条消息将自动删除）：\n"
        "第 1 行：供应商名称（如 <code>DeepSeek</code>）\n"
        "第 2 行：API Base（如 <code>https://api.deepseek.com/v1</code>）\n"
        "第 3 行：API Key（如 <code>sk-xxx</code>）",
    ),
    "edit_provider_name": (
        "修改供应商名称",
        "请输入新的供应商显示名称（如 <code>DeepSeek 官方</code>）：",
    ),
    "edit_provider_base": (
        "修改 API Base",
        "请输入对应协议的接口地址（必须以 <code>http://</code> 或 <code>https://</code> 开头）：",
    ),
    "edit_provider_key": (
        "更换 API Key",
        "请输入新的 API Key（私聊发送后将自动删除该消息）：",
    ),
    "add_model": (
        "新增模型",
        "直接输入厂商原生模型 ID <code>model_key</code>（无需 <code>openai/</code> 前缀）：\n"
        "• 基础格式：<code>deepseek-ai/DeepSeek-V3</code> 或 <code>deepseek-chat | DeepSeek-V3</code>\n"
        "• 可选一步附带能力与单价：\n"
        "  <code>model_key | 显示名 | vision,reasoning | 输入价,缓存价,输出价</code>\n"
        "  （例：<code>gpt-4.1 | GPT-4.1 | vision | 2000,500,8000</code>）",
    ),
    "edit_model_key": (
        "修改调用标识 (model_key)",
        "请输入新的厂商原生模型 ID（如 <code>deepseek-ai/DeepSeek-V3</code>、<code>claude-sonnet-4-5</code>）：",
    ),
    "edit_model_name": (
        "修改模型显示名称",
        "请输入新的模型显示名称（如 <code>DeepSeek-V3</code>）：",
    ),
    "edit_model_input_price": (
        "常规输入单价 (Credits/1M Tokens)",
        "请输入常规输入每百万 Token 消耗的 Credits（非负数字，如 <code>2000</code>）：",
    ),
    "edit_model_cache_price": (
        "缓存命中输入单价 (Credits/1M Tokens)",
        "请输入缓存命中输入每百万 Token 消耗的 Credits（非负数字，如 <code>500</code>；发送 <code>-</code> 则与常规输入同价）：",
    ),
    "edit_model_output_price": (
        "输出单价 (Credits/1M Tokens)",
        "请输入输出每百万 Token 消耗的 Credits（非负数字，如 <code>8000</code>）：",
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
        "每日 Credits 限额",
        "请输入该群每日 Credits 上限（非负数字，默认 1000，按群时区每日 00:00 重置；填 0 则禁用本群问答）",
    ),
    "daily_question_limit": (
        "agent_daily_question_limit",
        "每日问答次数上限",
        "请输入该群每日问答次数上限（非负整数，默认 200，按群时区每日 00:00 重置；填 0 则禁用本群问答）",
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
    "max_iterations": (
        "agent_max_iterations",
        "最大迭代轮数",
        "请输入本群单次问答允许的最大工具调用迭代轮数（整数，1 ~ 20），发送 <code>-</code> 恢复继承全局默认",
    ),
}
