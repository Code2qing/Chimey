"""主动讨论配置：统一中心面板、开关、介入模式、参数配置与负反馈重置。"""

import html
import math

import redis.asyncio as aioredis
from aiogram import F
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from src.bot.filters.admin import SuperAdminFilter
from src.bot.handlers.admin import admin_router
from src.bot.states import AdminPanelInputState
from src.bot.utils.chat_status import invalidate_chat_proactive_config, set_chat_proactive_config
from src.bot.utils.sender import safe_send_message
from src.db.redis import get_redis_client
from src.db.repositories import ChatRepository
from src.db.repositories import chat_repo as default_chat_repo
from src.db.session import SessionFactory
from src.i18n import resolve_admin_locale, t
from src.services.global_config_schema import (
    MAX_AGENT_MAX_ITERATIONS,
    MIN_AGENT_MAX_ITERATIONS,
)
from src.services.proactive.state import ProactiveStateManager

from .consts import (
    ADVANCED_CONFIG_ITEMS,
    AGENT_FLOW_CONTROL_ITEMS,
    LLM_HUB_INPUT_FIELDS,
    PROACTIVE_MODES,
    QUIET_HOURS_RE,
    get_advanced_config_item,
    get_flow_control_item,
    get_proactive_mode_label,
)
from .group_keyboards import (
    _build_flowctl_keyboard,
    _build_proactive_center_keyboard,
    _render_flowctl_text,
    _render_proactive_center_text,
)
from .providers import handle_llm_hub_input
from .stats import fetch_proactive_runtime_stats
from .utils import _edit_panel, _get_chat_or_alert, _parse_cb_chat_id, _send_panel_message


async def _load_proactive_center_parts(
    session_factory: SessionFactory,
    chat_id: int,
    repo: ChatRepository,
    redis_client: aioredis.Redis | None = None,
    *,
    locale: str | None = None,
) -> tuple:
    """读取群配置与 Redis 主动讨论实时指标，返回 (chat, 文本, 键盘)。"""
    async with session_factory() as session:
        chat = await repo.get_chat(session, chat_id)
    if not chat:
        return None, None, None
    try:
        r = redis_client or get_redis_client()
        runtime_stats = await fetch_proactive_runtime_stats(chat, chat_id, r)
    except Exception:
        runtime_stats = None
    is_penalty = bool(runtime_stats["is_penalty"]) if runtime_stats else False
    return (
        chat,
        _render_proactive_center_text(chat, runtime_stats=runtime_stats, locale=locale),
        _build_proactive_center_keyboard(chat, is_penalty=is_penalty, locale=locale),
    )


async def _refresh_proactive_center(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    chat_id: int,
    repo: ChatRepository,
    redis_client: aioredis.Redis | None = None,
    *,
    locale: str | None = None,
) -> bool:
    """原地刷新「📣 主动讨论中心」子面板；群组不存在时已弹窗提示并返回 False。"""
    eff_locale = locale or resolve_admin_locale(callback)
    chat, text, kb = await _load_proactive_center_parts(
        session_factory, chat_id, repo, redis_client, locale=eff_locale
    )
    if not chat:
        await callback.answer(
            t("common.alert.chat_not_found", eff_locale, chat_id=chat_id), show_alert=True
        )
        return False
    await _edit_panel(callback, text, kb, is_html=True)
    return True


@admin_router.callback_query(F.data.startswith("adm:promenu:"), SuperAdminFilter())
async def cb_proactive_center(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    redis_client: aioredis.Redis | None = None,
) -> None:
    """进入「📣 主动讨论中心」二级子面板。"""
    await state.clear()
    locale = resolve_admin_locale(callback)
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer(t("adm.err.invalid_param", locale), show_alert=True)
        return
    if await _refresh_proactive_center(
        callback, session_factory, chat_id, chat_repo, redis_client, locale=locale
    ):
        await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:pro_toggle:"), SuperAdminFilter())
async def cb_proactive_toggle(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    redis_client: aioredis.Redis | None = None,
) -> None:
    locale = resolve_admin_locale(callback)
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer(t("adm.err.invalid_param", locale), show_alert=True)
        return
    chat = await _get_chat_or_alert(callback, session_factory, chat_id, chat_repo, locale=locale)
    if not chat:
        return

    new_enabled = not chat.proactive_enabled
    r = redis_client or get_redis_client()

    await set_chat_proactive_config(
        r,
        session_factory,
        chat_id=chat_id,
        chat_repo=chat_repo,
        reset_neg_feedback=new_enabled,
        proactive_enabled=new_enabled,
        proactive_mode=chat.proactive_mode or "all",
    )
    if new_enabled:
        await ProactiveStateManager(r).clear_penalty_and_negative_feedbacks(chat_id)

    await callback.answer(
        t("adm.pro.toast.on", locale) if new_enabled else t("adm.pro.toast.off", locale)
    )
    await _refresh_proactive_center(
        callback, session_factory, chat_id, chat_repo, r, locale=locale
    )


@admin_router.callback_query(F.data.startswith("adm:pmode:"), SuperAdminFilter())
async def cb_proactive_mode(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    redis_client: aioredis.Redis | None = None,
) -> None:
    locale = resolve_admin_locale(callback)
    parts = callback.data.split(":", 3)
    chat_id = _parse_cb_chat_id(callback.data)
    mode = parts[3] if len(parts) > 3 else None
    if chat_id is None or mode not in PROACTIVE_MODES:
        await callback.answer(t("adm.err.invalid_param", locale), show_alert=True)
        return

    chat = await _get_chat_or_alert(callback, session_factory, chat_id, chat_repo, locale=locale)
    if not chat:
        return
    r = redis_client or get_redis_client()
    await set_chat_proactive_config(
        r, session_factory, chat_id=chat_id, chat_repo=chat_repo, proactive_mode=mode
    )

    await callback.answer(
        t("adm.pro.toast.mode_set", locale, mode=get_proactive_mode_label(mode, locale))
    )
    await _refresh_proactive_center(
        callback, session_factory, chat_id, chat_repo, r, locale=locale
    )


@admin_router.callback_query(F.data.startswith("adm:cfgmenu:"), SuperAdminFilter())
async def cb_advanced_config_menu(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    redis_client: aioredis.Redis | None = None,
) -> None:
    """兼容旧回调 `adm:cfgmenu:`：直接打开合并后的「📣 主动讨论中心」。"""
    await state.clear()
    locale = resolve_admin_locale(callback)
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer(t("adm.err.invalid_param", locale), show_alert=True)
        return
    if await _refresh_proactive_center(
        callback, session_factory, chat_id, chat_repo, redis_client, locale=locale
    ):
        await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:cfg:"), SuperAdminFilter())
async def cb_advanced_config_input(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
) -> None:
    """进入某高级配置项的文本输入状态"""
    locale = resolve_admin_locale(callback)
    parts = callback.data.split(":", 3)
    chat_id = _parse_cb_chat_id(callback.data)
    key = parts[3] if len(parts) > 3 else None
    if chat_id is None or key not in ADVANCED_CONFIG_ITEMS:
        await callback.answer(t("adm.err.invalid_param", locale), show_alert=True)
        return
    chat = await _get_chat_or_alert(callback, session_factory, chat_id, chat_repo, locale=locale)
    if not chat:
        return

    db_field, label, hint = get_advanced_config_item(key, locale)
    current = getattr(chat, db_field, None)
    cur_disp = html.escape(str(current)) if current is not None else t("common.status.unset", locale)

    await state.clear()
    await state.set_state(AdminPanelInputState.waiting_config_value)
    await state.update_data(panel_chat_id=chat_id, config_key=key)
    await _edit_panel(
        callback,
        t("adm.pro.input_prompt", locale, label=html.escape(label), current=cur_disp, hint=hint),
        InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=t("adm.btn.back_proactive", locale),
                        callback_data=f"adm:promenu:{chat_id}",
                    )
                ]
            ]
        ),
        is_html=True,
    )
    await callback.answer()


def _parse_config_value(key: str, raw: str, *, locale: str | None = None):
    """解析高级配置或流控输入值；返回 (ok, 值或错误信息)。"""
    raw = raw.strip()
    if key == "quiet_hours":
        if raw in ("-", "无", "none", "None", "NONE", ""):
            return True, None
        if QUIET_HOURS_RE.match(raw):
            return True, raw
        return False, t("adm.pro.err.quiet_format", locale)
    if key == "max_iterations":
        if raw in ("-", "无", "none", "None", "NONE", ""):
            return True, None
        try:
            val = int(raw)
        except ValueError:
            return (
                False,
                t(
                    "adm.pro.err.max_iter_int",
                    locale,
                    min_val=MIN_AGENT_MAX_ITERATIONS,
                    max_val=MAX_AGENT_MAX_ITERATIONS,
                ),
            )
        return True, val
    if key in ("daily_limit", "utility_delay", "banter_delay"):
        try:
            f_val = float(raw)
        except ValueError:
            return False, t("adm.pro.err.non_neg_num", locale)
        if not math.isfinite(f_val) or f_val < 0:
            return False, t("adm.pro.err.non_neg_num", locale)
        if key == "daily_limit":
            return True, int(f_val) if f_val.is_integer() else f_val
        return True, f_val
    try:
        val = int(raw)
    except ValueError:
        return False, t("adm.pro.err.int_required", locale)
    if val < 0:
        return False, t("adm.pro.err.non_neg_int", locale)
    return True, val


_PROACTIVE_UPPER_BOUNDS: dict[str, int | float] = {
    "cooldown_utility": 86400 * 7,
    "cooldown_banter": 86400 * 7,
    "min_message_gap": 100000,
    "max_daily_banter": 1000,
    "velocity_window": 86400,
    "velocity_msgs": 10000,
    "velocity_users": 10000,
    "utility_delay": 3600.0,
    "banter_delay": 3600.0,
}


def _validate_flow_bounds(
    scope: str, key: str, parsed, items: dict, *, locale: str | None = None
) -> str | None:
    """校验问答流控与主动雷达上下界约束；通过返回 None，失败返回错误文案。"""
    if scope == "proactive":
        if key == "velocity_window" and parsed < 10:
            return t("adm.pro.err.velocity_window_min", locale)
        if key in ("velocity_msgs", "velocity_users") and parsed < 1:
            _, item_label, _ = get_advanced_config_item(key, locale)
            return t("adm.pro.err.min_one", locale, label=item_label)
        max_bound = _PROACTIVE_UPPER_BOUNDS.get(key)
        if max_bound is not None and isinstance(parsed, (int, float)) and parsed > max_bound:
            _, item_label, _ = get_advanced_config_item(key, locale)
            return t("adm.pro.err.max_bound", locale, label=item_label, max_val=max_bound)
        return None
    if scope == "agent_flow" and key == "max_iterations":
        if parsed is None:
            return None
        if parsed < MIN_AGENT_MAX_ITERATIONS or parsed > MAX_AGENT_MAX_ITERATIONS:
            return t(
                "adm.pro.err.max_iter_range",
                locale,
                min_val=MIN_AGENT_MAX_ITERATIONS,
                max_val=MAX_AGENT_MAX_ITERATIONS,
            )
        return None
    if scope != "agent_flow" or parsed >= 1:
        return None
    if key == "max_concurrency":
        return t("adm.pro.err.concurrency_min", locale)
    if key in ("user_rate_limit_count", "user_rate_limit_window"):
        _, item_label, _ = get_flow_control_item(key, locale)
        return t("adm.pro.err.min_one", locale, label=item_label)
    return None


async def _persist_config_value(
    session_factory: SessionFactory,
    repo: ChatRepository,
    redis_client: aioredis.Redis | None,
    scope: str,
    key: str,
    db_field: str,
    parsed,
    chat_id: int,
) -> None:
    """按配置作用域开启短写事务持久化参数（并在提交后同步 Redis 缓存）。"""
    if scope == "agent_flow":
        async with session_factory.begin() as session:
            await repo.update_agent_flow_control(session, chat_id=chat_id, **{db_field: parsed})
        return
    if key == "quiet_hours" and parsed is None:
        async with session_factory.begin() as session:
            await repo.update_proactive_config(session, chat_id=chat_id, proactive_quiet_hours=None)
        await invalidate_chat_proactive_config(redis_client or get_redis_client(), chat_id)
        return
    r = redis_client or get_redis_client()
    await set_chat_proactive_config(
        r, session_factory, chat_id=chat_id, chat_repo=repo, **{db_field: parsed}
    )


async def _send_updated_config_menu(
    bot,
    chat_id_to_reply: int,
    target_chat_id: int,
    scope: str,
    session_factory: SessionFactory,
    repo: ChatRepository,
    redis_client: aioredis.Redis | None = None,
    *,
    locale: str | None = None,
) -> None:
    """文本输入保存成功后发送完整更新后的流控或主动讨论中心面板。"""
    if scope == "agent_flow":
        async with session_factory() as session:
            chat = await repo.get_chat(session, target_chat_id)
        if not chat:
            return
        menu_text = _render_flowctl_text(chat, locale=locale)
        menu_keyboard = _build_flowctl_keyboard(chat, target_chat_id, locale=locale)
    else:
        chat, menu_text, menu_keyboard = await _load_proactive_center_parts(
            session_factory, target_chat_id, repo, redis_client, locale=locale
        )
        if not chat:
            return
    await _send_panel_message(
        bot,
        chat_id_to_reply,
        menu_text,
        reply_markup=menu_keyboard,
        is_html=True,
    )


@admin_router.message(
    AdminPanelInputState.waiting_config_value,
    SuperAdminFilter(),
    F.chat.type == "private",
    F.text,
)
async def handle_config_value_input(
    message: Message,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    redis_client: aioredis.Redis | None = None,
) -> None:
    bot = message.bot
    locale = resolve_admin_locale(message)
    data = await state.get_data()
    chat_id, key, scope = data.get("panel_chat_id"), data.get("config_key"), data.get("config_scope", "proactive")
    if scope == "llm_hub":
        if key not in LLM_HUB_INPUT_FIELDS:
            await state.clear()
            await safe_send_message(bot, message.chat.id, t("adm.err.state_expired", locale), parse_mode=None)
            return
        await handle_llm_hub_input(message, state, session_factory)
        return
    items = AGENT_FLOW_CONTROL_ITEMS if scope == "agent_flow" else ADVANCED_CONFIG_ITEMS
    if not chat_id or key not in items:
        await state.clear()
        await safe_send_message(bot, message.chat.id, t("adm.err.state_expired", locale), parse_mode=None)
        return
    ok, parsed = _parse_config_value(key, message.text or "", locale=locale)
    bound_err = _validate_flow_bounds(scope, key, parsed, items, locale=locale) if ok else parsed
    if bound_err:
        await safe_send_message(
            bot,
            message.chat.id,
            t("adm.err.retry_or_cancel", locale, error=bound_err),
            reply_to_message_id=message.message_id,
            parse_mode=None,
        )
        return
    db_field, label, _hint = (
        get_flow_control_item(key, locale)
        if scope == "agent_flow"
        else get_advanced_config_item(key, locale)
    )
    await _persist_config_value(session_factory, chat_repo, redis_client, scope, key, db_field, parsed, chat_id)
    await state.clear()
    if parsed is None:
        display = (
            t("adm.pro.val_follow_global", locale)
            if key == "max_iterations"
            else t("adm.pro.val_cleared", locale)
        )
    else:
        display = parsed
    await _send_panel_message(
        bot,
        message.chat.id,
        t("adm.pro.updated_msg", locale, label=html.escape(label), value=html.escape(str(display))),
        is_html=True,
    )
    await _send_updated_config_menu(
        bot, message.chat.id, chat_id, scope, session_factory, chat_repo, redis_client, locale=locale
    )


@admin_router.callback_query(F.data.startswith("adm:reset_neg:"), SuperAdminFilter())
async def cb_reset_negative_feedback(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    redis_client: aioredis.Redis | None = None,
) -> None:
    locale = resolve_admin_locale(callback)
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer(t("adm.err.invalid_param", locale), show_alert=True)
        return
    chat = await _get_chat_or_alert(callback, session_factory, chat_id, chat_repo, locale=locale)
    if not chat:
        return

    async with session_factory.begin() as session:
        await chat_repo.reset_negative_feedback(session, chat_id)
    r = redis_client or get_redis_client()
    await ProactiveStateManager(r).clear_penalty_and_negative_feedbacks(chat_id)

    await callback.answer(t("adm.pro.toast.neg_reset", locale))
    await _refresh_proactive_center(
        callback, session_factory, chat_id, chat_repo, r, locale=locale
    )
