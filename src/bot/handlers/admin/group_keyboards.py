"""群组二级子面板（基础设置、时区、人设、主动讨论中心、问答流控）的文本与键盘渲染。"""

import html
from typing import Any

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from src.bot.utils.chat_status import (
    DEFAULT_PROACTIVE_BANTER_DELAY_SECONDS,
    DEFAULT_PROACTIVE_UTILITY_DELAY_SECONDS,
    DEFAULT_PROACTIVE_VELOCITY_MSG_THRESHOLD,
    DEFAULT_PROACTIVE_VELOCITY_USER_THRESHOLD,
    DEFAULT_PROACTIVE_VELOCITY_WINDOW_SECONDS,
)
from src.services.billing import format_limit_amount
from src.services.global_config import get_global_config
from src.services.global_config_schema import (
    MAX_AGENT_MAX_ITERATIONS,
    MIN_AGENT_MAX_ITERATIONS,
    normalize_chat_max_iterations,
)
from src.services.persona import format_prompt_preview, resolve_chat_persona

from .consts import (
    ADVANCED_CONFIG_ITEMS,
    AGENT_FLOW_CONTROL_ITEMS,
    PROACTIVE_MODES,
    TZ_PRESETS,
)
from .utils import _grid_buttons

_ADV_UNITS = {
    "cooldown_utility": "s",
    "cooldown_banter": "s",
    "min_message_gap": "条",
    "max_daily_banter": "次",
    "velocity_window": "s",
    "velocity_msgs": "条",
    "velocity_users": "人",
    "utility_delay": "s",
    "banter_delay": "s",
}


def _format_num_compact(val: Any) -> str:
    if isinstance(val, float) and val.is_integer():
        return str(int(val))
    return str(val)


def _format_window_label(seconds: int) -> str:
    if seconds >= 60 and seconds % 60 == 0:
        return f"近 {seconds // 60} 分钟"
    return f"近 {seconds} 秒"


def _normalize_bot_id(chat: Any) -> int | None:
    raw = getattr(chat, "bot_id", None)
    return raw if isinstance(raw, int) and not isinstance(raw, bool) else None


def _render_basic_settings_text(chat: Any, bot_label: str | None = None) -> str:
    """渲染「⚙️ 基础设置」子面板文本（受控 HTML，动态字段严格转义）。"""
    bot_id = _normalize_bot_id(chat)
    bot_disp = bot_label or (f"ID {bot_id}" if bot_id else "未指定（首个自动绑定）")
    source_desc = (
        "Bot API（常规推荐；在 @BotFather 开启 Bot-to-Bot 后亦可接收其他机器人消息）"
        if chat.ingestion_source == "bot"
        else "Userbot（个人号旁路监听）"
    )
    safe_title = html.escape(chat.title or "未知群组")
    safe_tz = html.escape(str(chat.timezone))
    safe_src = html.escape(str(chat.ingestion_source))
    safe_bot = html.escape(str(bot_disp))
    return (
        f"⚙️ <b>基础设置</b>\n"
        f"<b>{safe_title}</b> (<code>{chat.chat_id}</code>)\n\n"
        f"- <b>群组时区</b>：<code>{safe_tz}</code>\n"
        f"- <b>消息导入源</b>：<code>{safe_src}</code>（{source_desc}）\n"
        f"- <b>负责 Bot</b>：<code>{safe_bot}</code>\n\n"
        "点击下方按钮切换或修改对应环境配置。"
    )


def _build_basic_settings_keyboard(
    chat: Any, bot_label: str | None = None
) -> InlineKeyboardMarkup:
    """构建「⚙️ 基础设置」子面板内联键盘。"""
    cid = chat.chat_id
    bot_id = _normalize_bot_id(chat)
    bot_short = bot_label or (str(bot_id) if bot_id else "自动绑定")
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"🌍 时区：{chat.timezone}",
                    callback_data=f"adm:tzmenu:{cid}",
                ),
                InlineKeyboardButton(
                    text=f"📥 导入源：{chat.ingestion_source}",
                    callback_data=f"adm:toggle_source:{cid}",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=f"🤖 负责 Bot：{bot_short}",
                    callback_data=f"adm:cbot_menu:{cid}",
                )
            ],
            [InlineKeyboardButton(text="🔙 返回群组设置", callback_data=f"adm:menu:{cid}")],
        ]
    )


def _build_tzmenu_keyboard(chat_id: int) -> InlineKeyboardMarkup:
    """构建两列排布的群组时区选择键盘。"""
    preset_btns = [
        InlineKeyboardButton(text=tz, callback_data=f"adm:settz:{chat_id}:{tz}")
        for tz in TZ_PRESETS
    ]
    rows = _grid_buttons(preset_btns, cols=2)
    rows.append([InlineKeyboardButton(text="✏️ 自定义输入…", callback_data=f"adm:tzcustom:{chat_id}")])
    rows.append([InlineKeyboardButton(text="🔙 返回基础设置", callback_data=f"adm:basic:{chat_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _render_prompt_menu_text(chat: Any) -> str:
    """渲染「🎭 人设配置」子面板文本（受控 HTML，所有动态字段严格转义）。"""
    state = resolve_chat_persona(chat)
    safe_title = html.escape(chat.title or "未知群组")
    header = f"🎭 <b>群组人设配置</b>\n<b>{safe_title}</b> (<code>{chat.chat_id}</code>)\n\n"
    if state.mode == "custom" and state.prompt:
        safe_preview = html.escape(format_prompt_preview(state.prompt))
        return (
            f"{header}"
            "- <b>当前模式</b>：手动自定义人设（群内 <code>/persona</code> 已锁定不可覆盖）\n\n"
            f"当前人设内容：\n<blockquote>{safe_preview}</blockquote>\n\n"
            "可切换为预设人设、修改手动文本，或恢复系统默认人设。"
        )
    if state.mode == "preset" and state.preset_name and state.prompt:
        safe_name = html.escape(state.preset_name)
        safe_preview = html.escape(format_prompt_preview(state.prompt))
        desc_line = (
            f"- <b>对外简介</b>：{html.escape(state.preset_description)}\n"
            if state.preset_description
            else ""
        )
        return (
            f"{header}"
            f"- <b>当前模式</b>：预设人设「<b>{safe_name}</b>」（动态同步）\n"
            f"{desc_line}\n"
            f"当前生效提示词：\n<blockquote>{safe_preview}</blockquote>\n\n"
            "可更换其他预设、改为手动输入，或恢复系统默认人设。"
        )
    return (
        f"{header}"
        "- <b>当前模式</b>：系统默认人设（未自定义，未绑定预设）\n\n"
        "可为本群指定预设人设，或手动输入专属人设文本。"
    )


def _build_prompt_menu_keyboard(chat: Any) -> InlineKeyboardMarkup:
    """构建「🎭 人设配置」子面板键盘。"""
    chat_id = chat if isinstance(chat, int) else chat.chat_id
    state = resolve_chat_persona(None if isinstance(chat, int) else chat)
    edit_label = "✏️ 修改手动人设" if state.mode == "custom" else "✏️ 手动输入人设"
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text="🎭 选择预设人设", callback_data=f"adm:prompt_presets:{chat_id}:0"
            ),
            InlineKeyboardButton(text=edit_label, callback_data=f"adm:prompt:{chat_id}"),
        ]
    ]
    if isinstance(chat, int) or state.mode != "default":
        rows.append(
            [
                InlineKeyboardButton(
                    text="🗑️ 恢复默认人设", callback_data=f"adm:prompt_clear:{chat_id}"
                )
            ]
        )
    rows.append([InlineKeyboardButton(text="🔙 返回群组设置", callback_data=f"adm:menu:{chat_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _render_proactive_center_text(
    chat: Any, runtime_stats: dict[str, Any] | None = None
) -> str:
    """渲染整合开关、策略参数与实时状态指标的「📣 主动讨论中心」文本（受控 HTML）。"""
    mode_label = html.escape(str(PROACTIVE_MODES.get(chat.proactive_mode, chat.proactive_mode)))
    status_line = f"🟢 已开启（{mode_label}）" if chat.proactive_enabled else "🔴 已关闭"
    safe_title = html.escape(chat.title or "未知群组")
    safe_quiet = html.escape(str(chat.proactive_quiet_hours or "未设置"))
    v_win = getattr(
        chat, "proactive_velocity_window_seconds", DEFAULT_PROACTIVE_VELOCITY_WINDOW_SECONDS
    )
    v_msgs = getattr(
        chat, "proactive_velocity_msg_threshold", DEFAULT_PROACTIVE_VELOCITY_MSG_THRESHOLD
    )
    v_users = getattr(
        chat, "proactive_velocity_user_threshold", DEFAULT_PROACTIVE_VELOCITY_USER_THRESHOLD
    )
    u_delay = _format_num_compact(
        getattr(chat, "proactive_utility_delay_seconds", DEFAULT_PROACTIVE_UTILITY_DELAY_SECONDS)
    )
    b_delay = _format_num_compact(
        getattr(chat, "proactive_banter_delay_seconds", DEFAULT_PROACTIVE_BANTER_DELAY_SECONDS)
    )
    lines = [
        f"📣 <b>主动讨论中心</b>\n<b>{safe_title}</b> (<code>{chat.chat_id}</code>)\n",
        f"- <b>当前状态</b>：{status_line}",
        f"- <b>冷却时间</b>：实用 <code>{chat.proactive_cooldown_utility}s</code> ｜ 闲聊 <code>{chat.proactive_cooldown_banter}s</code>",
        f"- <b>触发门槛</b>：间隔 ≥ <code>{chat.proactive_min_message_gap}</code> 条 ｜ 闲聊上限 <code>{chat.proactive_max_daily_banter}</code> 次/天",
        f"- <b>热度雷达</b>：窗口 <code>{v_win}s</code> ｜ 消息 ≥ <code>{v_msgs}</code> 条 ｜ 人数 ≥ <code>{v_users}</code> 人",
        f"- <b>插话前等待</b>：实用 <code>{u_delay}s</code> ｜ 闲聊 <code>{b_delay}s</code>",
        f"- <b>免打扰时段</b>：<code>{safe_quiet}</code>",
        f"- <b>累计负反馈</b>：<code>{chat.proactive_negative_feedback_count}</code> 次",
    ]
    if runtime_stats is not None:
        u_stat = f"⏳冷却中({runtime_stats['remain_u']}s)" if runtime_stats["in_cd_u"] else "✅就绪"
        b_stat = f"⏳冷却中({runtime_stats['remain_b']}s)" if runtime_stats["in_cd_b"] else "✅就绪"
        penalty_str = "⚠️ 惩罚静默中" if runtime_stats["is_penalty"] else "正常"
        win_sec = int(runtime_stats.get("velocity_window") or v_win or 120)
        lines.extend(
            [
                "",
                "📈 <b>实时活跃度指标</b>：",
                f"- 冷却状态：实用 {u_stat} ｜ 闲聊 {b_stat}",
                f"- 距上次发言：<code>{runtime_stats['msg_counter']}/{chat.proactive_min_message_gap}</code> 条 ｜ 惩罚：{penalty_str}",
                f"- {_format_window_label(win_sec)}热度：<code>{runtime_stats['v_msgs']}</code> 条消息 / <code>{runtime_stats['v_users']}</code> 位群友",
            ]
        )
    lines.append("\n点击下方参数按钮可修改数值，发送 /cancel 可取消输入。")
    return "\n".join(lines)


def _format_adv_btn_text(key: str, label: str, current: Any) -> str:
    if key == "quiet_hours":
        return f"🌙 免打扰：{current or '未设置'}"
    unit = _ADV_UNITS.get(key, "")
    val = f"{_format_num_compact(current)}{unit}" if current is not None else "未设置"
    return f"{label}：{val}"


def _build_proactive_center_keyboard(
    chat: Any, is_penalty: bool = False
) -> InlineKeyboardMarkup:
    """构建「📣 主动讨论中心」条件渲染与两列 5 行平铺参数键盘。"""
    cid = chat.chat_id
    toggle_text = "📣 状态：🟢 已开启" if chat.proactive_enabled else "📣 状态：🔴 已关闭"
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(text=toggle_text, callback_data=f"adm:pro_toggle:{cid}"),
            InlineKeyboardButton(text="🔄 刷新状态", callback_data=f"adm:promenu:{cid}"),
        ]
    ]
    if chat.proactive_enabled:
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{'✅ ' if chat.proactive_mode == m else ''}{label}",
                    callback_data=f"adm:pmode:{cid}:{m}",
                )
                for m, label in PROACTIVE_MODES.items()
            ]
        )
    adv_btns = [
        InlineKeyboardButton(
            text=_format_adv_btn_text(key, label, getattr(chat, db_field, None)),
            callback_data=f"adm:cfg:{cid}:{key}",
        )
        for key, (db_field, label, _hint) in ADVANCED_CONFIG_ITEMS.items()
    ]
    rows.extend(_grid_buttons(adv_btns, cols=2))

    neg_count = getattr(chat, "proactive_negative_feedback_count", 0) or 0
    if neg_count > 0 or is_penalty:
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"🧹 重置负反馈 ({neg_count})",
                    callback_data=f"adm:reset_neg:{cid}",
                )
            ]
        )
    rows.append([InlineKeyboardButton(text="🔙 返回群组设置", callback_data=f"adm:menu:{cid}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _format_flow_btn_text(key: str, label: str, current: Any) -> str:
    if key == "daily_limit" and current is not None:
        disp = format_limit_amount(float(current))
    elif key == "max_iterations":
        normalized = normalize_chat_max_iterations(current)
        if normalized is not None:
            disp = f"{normalized}轮"
        else:
            disp = f"全局({get_global_config().llm_max_iterations})"
    else:
        disp = str(current) if current is not None else "未设置"
    return f"{label}：{disp}"


def _build_flowctl_keyboard(chat: Any, chat_id: int) -> InlineKeyboardMarkup:
    """构建两列网格排布的 Agent 问答流控配置菜单。"""
    btns = [
        InlineKeyboardButton(
            text=_format_flow_btn_text(key, label, getattr(chat, db_field, None)),
            callback_data=f"adm:flow:{chat_id}:{key}",
        )
        for key, (db_field, label, _hint) in AGENT_FLOW_CONTROL_ITEMS.items()
    ]
    rows = _grid_buttons(btns, cols=2)
    rows.append([InlineKeyboardButton(text="🔙 返回群组设置", callback_data=f"adm:menu:{chat_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _render_flowctl_text(chat: Any) -> str:
    """渲染 Agent 问答流控配置详情文本（受控 HTML）。"""
    count = getattr(chat, "agent_user_rate_limit_count", 5)
    window = getattr(chat, "agent_user_rate_limit_window", 600)
    daily_disp = format_limit_amount(float(getattr(chat, "agent_daily_limit", 1000.0) or 0.0))
    q_limit = getattr(chat, "agent_daily_question_limit", 200)
    if not isinstance(q_limit, int) or isinstance(q_limit, bool):
        q_limit = 200
    normalized_iter = normalize_chat_max_iterations(getattr(chat, "agent_max_iterations", None))
    global_iter = get_global_config().llm_max_iterations
    if normalized_iter is not None:
        iter_disp = f"{normalized_iter} 轮（群覆写）"
    else:
        iter_disp = f"跟随全局 ({global_iter} 轮)"
    return (
        "🚦 <b>问答流控配置</b>\n\n"
        f"- <b>并发问答数</b>：<code>{chat.agent_max_concurrency}</code>（该群同时进行的问答上限）\n"
        f"- <b>每日 Credits 限额</b>：<code>{daily_disp}</code>（按群时区每日 00:00 重置；准入预检拦截超额请求）\n"
        f"- <b>每日问答次数上限</b>：<code>{q_limit}</code>（按群时区每日 00:00 重置；Credits 之外的次数保底）\n"
        f"- <b>个人频次上限 / 个人时间窗口</b>：<code>{count}</code> 次 / <code>{window}</code> 秒（单人滑动时间窗口）\n"
        f"- <b>单次最多工具轮数</b>：<code>{iter_disp}</code>（单次问答最多调用几轮检索/搜索工具，{MIN_AGENT_MAX_ITERATIONS} ~ {MAX_AGENT_MAX_ITERATIONS}）\n\n"
        "点击下方按钮修改，并发数/频次上限/时间窗口至少为 1。"
    )
