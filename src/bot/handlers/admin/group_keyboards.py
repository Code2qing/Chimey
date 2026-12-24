"""群组二级子面板（基础设置、语言、时区、人设、主动讨论中心、问答流控）的文本与键盘渲染。"""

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
from src.i18n import (
    LOCALE_EN,
    LOCALE_ZH_CN,
    get_locale_display_name,
    normalize_locale,
    resolve_chat_locale,
    t,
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
    get_advanced_config_item,
    get_flow_control_item,
    get_proactive_mode_label,
)
from .utils import _grid_buttons


def _format_num_compact(val: Any) -> str:
    if isinstance(val, float) and val.is_integer():
        return str(int(val))
    return str(val)


def _format_window_label(seconds: int, locale: str | None = None) -> str:
    if seconds >= 60 and seconds % 60 == 0:
        return t("adm.pro.win_min", locale, minutes=seconds // 60)
    return t("adm.pro.win_sec", locale, seconds=seconds)


def _normalize_bot_id(chat: Any) -> int | None:
    raw = getattr(chat, "bot_id", None)
    return raw if isinstance(raw, int) and not isinstance(raw, bool) else None


def _format_chat_lang_display(chat: Any, locale: str | None = None, *, short: bool = False) -> str:
    raw_lang = getattr(chat, "language", None)
    override = normalize_locale(raw_lang if isinstance(raw_lang, str) else None)
    if override is not None:
        return get_locale_display_name(override)
    if short:
        return t("common.lang.follow_global", locale)
    effective = get_locale_display_name(resolve_chat_locale(None))
    return t("adm.basic.lang_follow", locale, effective=effective)


def _render_basic_settings_text(
    chat: Any, bot_label: str | None = None, *, locale: str | None = None
) -> str:
    """渲染「⚙️ 基础设置」子面板文本（受控 HTML，动态字段严格转义）。"""
    bot_id = _normalize_bot_id(chat)
    bot_disp = bot_label or (f"ID {bot_id}" if bot_id else t("adm.basic.bot_unassigned", locale))
    source_desc = (
        t("adm.basic.source_bot", locale)
        if chat.ingestion_source == "bot"
        else t("adm.basic.source_userbot", locale)
    )
    return t(
        "adm.basic.body",
        locale,
        title=html.escape(chat.title or t("common.unknown_group", locale)),
        chat_id=chat.chat_id,
        tz=html.escape(str(chat.timezone)),
        lang=html.escape(_format_chat_lang_display(chat, locale, short=False)),
        source=html.escape(str(chat.ingestion_source)),
        source_desc=source_desc,
        bot=html.escape(str(bot_disp)),
    )


def _build_basic_settings_keyboard(
    chat: Any, bot_label: str | None = None, *, locale: str | None = None
) -> InlineKeyboardMarkup:
    """构建「⚙️ 基础设置」子面板内联键盘。"""
    cid = chat.chat_id
    bot_id = _normalize_bot_id(chat)
    bot_short = bot_label or (str(bot_id) if bot_id else t("adm.basic.bot_auto", locale))
    lang_short = _format_chat_lang_display(chat, locale, short=True)
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=t("adm.basic.btn.tz", locale, tz=chat.timezone),
                    callback_data=f"adm:tzmenu:{cid}",
                ),
                InlineKeyboardButton(
                    text=t("adm.basic.btn.lang", locale, lang=lang_short),
                    callback_data=f"adm:langmenu:{cid}",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=t("adm.basic.btn.source", locale, source=chat.ingestion_source),
                    callback_data=f"adm:toggle_source:{cid}",
                ),
                InlineKeyboardButton(
                    text=t("adm.basic.btn.bot", locale, bot=bot_short),
                    callback_data=f"adm:cbot_menu:{cid}",
                ),
            ],
            [InlineKeyboardButton(text=t("adm.btn.back_chat", locale), callback_data=f"adm:menu:{cid}")],
        ]
    )


def _render_chat_lang_menu_text(chat: Any, *, locale: str | None = None) -> str:
    """渲染单群语言选择子面板文本。"""
    current = _format_chat_lang_display(chat, locale, short=False)
    return t("adm.lang.menu_title", locale, current=html.escape(current))


def _build_chat_lang_menu_keyboard(chat: Any, *, locale: str | None = None) -> InlineKeyboardMarkup:
    """构建单群语言选择键盘（跟随全局 / 简体中文 / English）。"""
    cid = chat.chat_id
    raw_lang = getattr(chat, "language", None)
    current = normalize_locale(raw_lang if isinstance(raw_lang, str) else None)
    follow_mark = "✅ " if current is None else ""
    zh_mark = "✅ " if current == LOCALE_ZH_CN else ""
    en_mark = "✅ " if current == LOCALE_EN else ""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"{follow_mark}{t('adm.lang.btn.follow', locale)}",
                    callback_data=f"adm:setlang:{cid}:auto",
                )
            ],
            [
                InlineKeyboardButton(
                    text=f"{zh_mark}🇨🇳 简体中文",
                    callback_data=f"adm:setlang:{cid}:{LOCALE_ZH_CN}",
                ),
                InlineKeyboardButton(
                    text=f"{en_mark}🇺🇸 English",
                    callback_data=f"adm:setlang:{cid}:{LOCALE_EN}",
                ),
            ],
            [InlineKeyboardButton(text=t("adm.btn.back_basic", locale), callback_data=f"adm:basic:{cid}")],
        ]
    )


def _build_tzmenu_keyboard(chat_id: int, *, locale: str | None = None) -> InlineKeyboardMarkup:
    """构建两列排布的群组时区选择键盘。"""
    preset_btns = [
        InlineKeyboardButton(text=tz, callback_data=f"adm:settz:{chat_id}:{tz}")
        for tz in TZ_PRESETS
    ]
    rows = _grid_buttons(preset_btns, cols=2)
    rows.append(
        [InlineKeyboardButton(text=t("adm.tz.btn.custom", locale), callback_data=f"adm:tzcustom:{chat_id}")]
    )
    rows.append(
        [InlineKeyboardButton(text=t("adm.btn.back_basic", locale), callback_data=f"adm:basic:{chat_id}")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _render_prompt_menu_text(chat: Any, *, locale: str | None = None) -> str:
    """渲染「🎭 人设配置」子面板文本（受控 HTML，所有动态字段严格转义）。"""
    state = resolve_chat_persona(chat)
    safe_title = html.escape(chat.title or t("common.unknown_group", locale))
    header = t("adm.prompt.header", locale, title=safe_title, chat_id=chat.chat_id)
    if state.mode == "custom" and state.prompt:
        safe_preview = html.escape(format_prompt_preview(state.prompt, locale=locale))
        return t("adm.prompt.body_custom", locale, header=header, preview=safe_preview)
    if state.mode == "preset" and state.preset_name and state.prompt:
        safe_name = html.escape(state.preset_name)
        safe_preview = html.escape(format_prompt_preview(state.prompt, locale=locale))
        desc_line = (
            t("adm.prompt.desc_line", locale, desc=html.escape(state.preset_description))
            if state.preset_description
            else ""
        )
        return t(
            "adm.prompt.body_preset",
            locale,
            header=header,
            name=safe_name,
            desc_line=desc_line,
            preview=safe_preview,
        )
    return t("adm.prompt.body_default", locale, header=header)


def _build_prompt_menu_keyboard(chat: Any, *, locale: str | None = None) -> InlineKeyboardMarkup:
    """构建「🎭 人设配置」子面板键盘。"""
    chat_id = chat if isinstance(chat, int) else chat.chat_id
    state = resolve_chat_persona(None if isinstance(chat, int) else chat)
    edit_label = (
        t("adm.prompt.btn.edit_custom", locale)
        if state.mode == "custom"
        else t("adm.prompt.btn.add_custom", locale)
    )
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text=t("adm.prompt.btn.pick_preset", locale),
                callback_data=f"adm:prompt_presets:{chat_id}:0",
            ),
            InlineKeyboardButton(text=edit_label, callback_data=f"adm:prompt:{chat_id}"),
        ]
    ]
    if isinstance(chat, int) or state.mode != "default":
        rows.append(
            [
                InlineKeyboardButton(
                    text=t("adm.prompt.btn.reset_default", locale),
                    callback_data=f"adm:prompt_clear:{chat_id}",
                )
            ]
        )
    rows.append([InlineKeyboardButton(text=t("adm.btn.back_chat", locale), callback_data=f"adm:menu:{chat_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _render_proactive_center_text(
    chat: Any,
    runtime_stats: dict[str, Any] | None = None,
    *,
    locale: str | None = None,
) -> str:
    """渲染整合开关、策略参数与实时状态指标的「📣 主动讨论中心」文本（受控 HTML）。"""
    mode_label = html.escape(get_proactive_mode_label(chat.proactive_mode, locale))
    status_line = (
        t("adm.pro.status_on", locale, mode=mode_label)
        if chat.proactive_enabled
        else t("adm.pro.status_off", locale)
    )
    safe_title = html.escape(chat.title or t("common.unknown_group", locale))
    safe_quiet = html.escape(str(chat.proactive_quiet_hours or t("common.status.unset", locale)))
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
        t("adm.pro.center_header", locale, title=safe_title, chat_id=chat.chat_id),
        t("adm.pro.line_status", locale, status=status_line),
        t(
            "adm.pro.line_cooldown",
            locale,
            cd_u=chat.proactive_cooldown_utility,
            cd_b=chat.proactive_cooldown_banter,
        ),
        t(
            "adm.pro.line_threshold",
            locale,
            gap=chat.proactive_min_message_gap,
            daily=chat.proactive_max_daily_banter,
        ),
        t("adm.pro.line_velocity", locale, win=v_win, msgs=v_msgs, users=v_users),
        t("adm.pro.line_delay", locale, u_delay=u_delay, b_delay=b_delay),
        t("adm.pro.line_quiet", locale, quiet=safe_quiet),
        t("adm.pro.line_neg", locale, count=chat.proactive_negative_feedback_count),
    ]
    if runtime_stats is not None:
        u_stat = (
            t("adm.pro.cd_cooling", locale, remain=runtime_stats["remain_u"])
            if runtime_stats["in_cd_u"]
            else t("adm.pro.cd_ready", locale)
        )
        b_stat = (
            t("adm.pro.cd_cooling", locale, remain=runtime_stats["remain_b"])
            if runtime_stats["in_cd_b"]
            else t("adm.pro.cd_ready", locale)
        )
        penalty_str = (
            t("adm.pro.penalty_active", locale)
            if runtime_stats["is_penalty"]
            else t("adm.pro.penalty_normal", locale)
        )
        win_sec = int(runtime_stats.get("velocity_window") or v_win or 120)
        lines.extend(
            [
                "",
                t("adm.pro.rt_header", locale),
                t("adm.pro.rt_cd", locale, u_stat=u_stat, b_stat=b_stat),
                t(
                    "adm.pro.rt_gap",
                    locale,
                    counter=runtime_stats["msg_counter"],
                    gap=chat.proactive_min_message_gap,
                    penalty=penalty_str,
                ),
                t(
                    "adm.pro.rt_velocity",
                    locale,
                    window=_format_window_label(win_sec, locale),
                    msgs=runtime_stats["v_msgs"],
                    users=runtime_stats["v_users"],
                ),
            ]
        )
    lines.append(t("adm.pro.footer_tip", locale))
    return "\n".join(lines)


def _adv_unit_for(key: str, locale: str | None = None) -> str:
    if key in ("cooldown_utility", "cooldown_banter", "velocity_window", "utility_delay", "banter_delay"):
        return "s"
    if key in ("min_message_gap", "velocity_msgs"):
        return t("adm.pro.unit.msgs", locale)
    if key == "max_daily_banter":
        return t("adm.pro.unit.times", locale)
    if key == "velocity_users":
        return t("adm.pro.unit.users", locale)
    return ""


def _format_adv_btn_text(key: str, label: str, current: Any, locale: str | None = None) -> str:
    if key == "quiet_hours":
        return t("adm.pro.btn.quiet", locale, val=current or t("common.status.unset", locale))
    unit = _adv_unit_for(key, locale)
    val = f"{_format_num_compact(current)}{unit}" if current is not None else t("common.status.unset", locale)
    return f"{label}: {val}" if locale == LOCALE_EN else f"{label}：{val}"


def _build_proactive_center_keyboard(
    chat: Any, is_penalty: bool = False, *, locale: str | None = None
) -> InlineKeyboardMarkup:
    """构建「📣 主动讨论中心」条件渲染与两列 5 行平铺参数键盘。"""
    cid = chat.chat_id
    toggle_text = (
        t("adm.pro.btn.status_on", locale)
        if chat.proactive_enabled
        else t("adm.pro.btn.status_off", locale)
    )
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(text=toggle_text, callback_data=f"adm:pro_toggle:{cid}"),
            InlineKeyboardButton(text=t("adm.pro.btn.refresh", locale), callback_data=f"adm:promenu:{cid}"),
        ]
    ]
    if chat.proactive_enabled:
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{'✅ ' if chat.proactive_mode == m else ''}{get_proactive_mode_label(m, locale)}",
                    callback_data=f"adm:pmode:{cid}:{m}",
                )
                for m in PROACTIVE_MODES
            ]
        )
    adv_btns = []
    for key in ADVANCED_CONFIG_ITEMS:
        db_field, label, _hint = get_advanced_config_item(key, locale)
        adv_btns.append(
            InlineKeyboardButton(
                text=_format_adv_btn_text(key, label, getattr(chat, db_field, None), locale),
                callback_data=f"adm:cfg:{cid}:{key}",
            )
        )
    rows.extend(_grid_buttons(adv_btns, cols=2))

    neg_count = getattr(chat, "proactive_negative_feedback_count", 0) or 0
    if neg_count > 0 or is_penalty:
        rows.append(
            [
                InlineKeyboardButton(
                    text=t("adm.pro.btn.reset_neg", locale, count=neg_count),
                    callback_data=f"adm:reset_neg:{cid}",
                )
            ]
        )
    rows.append([InlineKeyboardButton(text=t("adm.btn.back_chat", locale), callback_data=f"adm:menu:{cid}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _format_flow_btn_text(key: str, label: str, current: Any, locale: str | None = None) -> str:
    if key == "daily_limit" and current is not None:
        disp = format_limit_amount(float(current))
    elif key == "max_iterations":
        normalized = normalize_chat_max_iterations(current)
        if normalized is not None:
            disp = t("adm.flow.iter_btn_override", locale, val=normalized)
        else:
            disp = t("adm.flow.iter_btn_global", locale, val=get_global_config().llm_max_iterations)
    else:
        disp = str(current) if current is not None else t("common.status.unset", locale)
    return f"{label}: {disp}" if locale == LOCALE_EN else f"{label}：{disp}"


def _build_flowctl_keyboard(
    chat: Any, chat_id: int, *, locale: str | None = None
) -> InlineKeyboardMarkup:
    """构建两列网格排布的 Agent 问答流控配置菜单。"""
    btns = []
    for key in AGENT_FLOW_CONTROL_ITEMS:
        db_field, label, _hint = get_flow_control_item(key, locale)
        btns.append(
            InlineKeyboardButton(
                text=_format_flow_btn_text(key, label, getattr(chat, db_field, None), locale),
                callback_data=f"adm:flow:{chat_id}:{key}",
            )
        )
    rows = _grid_buttons(btns, cols=2)
    rows.append([InlineKeyboardButton(text=t("adm.btn.back_chat", locale), callback_data=f"adm:menu:{chat_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _render_flowctl_text(chat: Any, *, locale: str | None = None) -> str:
    """渲染 Agent 问答流控配置详情文本（受控 HTML）。"""
    count = getattr(chat, "agent_user_rate_limit_count", 5)
    window = getattr(chat, "agent_user_rate_limit_window", 600)
    daily_disp = format_limit_amount(float(getattr(chat, "agent_daily_limit", 1000.0) or 0.0))
    q_limit = getattr(chat, "agent_daily_question_limit", 200)
    if not isinstance(q_limit, int) or isinstance(q_limit, bool):
        q_limit = 200
    normalized_iter = normalize_chat_max_iterations(getattr(chat, "agent_max_iterations", None))
    global_iter = get_global_config().llm_max_iterations
    iter_disp = (
        t("adm.flow.iter_disp_override", locale, val=normalized_iter)
        if normalized_iter is not None
        else t("adm.flow.iter_disp_global", locale, val=global_iter)
    )
    return t(
        "adm.flow.body",
        locale,
        max_c=chat.agent_max_concurrency,
        daily=daily_disp,
        q_limit=q_limit,
        count=count,
        window=window,
        iter_disp=iter_disp,
        min_iter=MIN_AGENT_MAX_ITERATIONS,
        max_iter=MAX_AGENT_MAX_ITERATIONS,
    )
