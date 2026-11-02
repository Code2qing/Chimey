"""主动讨论配置：开关、介入模式、高级配置项、负反馈重置。"""

import redis.asyncio as aioredis
from aiogram import F
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from sqlalchemy.ext.asyncio import AsyncSession

from src.bot.filters.admin import SuperAdminFilter
from src.bot.handlers.admin import admin_router
from src.bot.states import AdminPanelInputState
from src.bot.utils.chat_status import set_chat_proactive_config
from src.bot.utils.sender import markdown_to_telegram_html, safe_send_message
from src.db.redis import get_redis_client
from src.db.repositories import ChatRepository
from src.db.repositories import chat_repo as default_chat_repo
from src.services.proactive.state import ProactiveStateManager

from .consts import (
    ADVANCED_CONFIG_ITEMS,
    AGENT_FLOW_CONTROL_ITEMS,
    LLM_HUB_INPUT_FIELDS,
    PROACTIVE_MODES,
    QUIET_HOURS_RE,
)
from .keyboards import _build_cfgmenu_keyboard, _build_flowctl_keyboard, _refresh_chat_menu
from .providers import handle_llm_hub_input
from .utils import _edit_panel, _get_chat_or_alert, _parse_cb_chat_id


@admin_router.callback_query(F.data.startswith("adm:pro_toggle:"), SuperAdminFilter())
async def cb_proactive_toggle(
    callback: CallbackQuery,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
    redis_client: aioredis.Redis | None = None,
) -> None:
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer("参数解析失败", show_alert=True)
        return
    repo = chat_repo or default_chat_repo
    chat = await _get_chat_or_alert(callback, session, chat_id, repo)
    if not chat:
        return

    new_enabled = not chat.proactive_enabled
    r = redis_client or get_redis_client()

    # 重新开启时自动解除惩罚静默并重置负反馈，让群组恢复健康就绪状态
    if new_enabled:
        state_mgr = ProactiveStateManager(r)
        await state_mgr.clear_penalty_and_negative_feedbacks(chat_id)
        await repo.reset_negative_feedback(session, chat_id)

    await set_chat_proactive_config(
        r,
        session,
        chat_id=chat_id,
        chat_repo=repo,
        proactive_enabled=new_enabled,
        proactive_mode=chat.proactive_mode or "all",
    )
    await session.commit()

    await callback.answer("🟢 主动讨论已开启" if new_enabled else "🔴 主动讨论已关闭")
    await _refresh_chat_menu(callback, session, chat_id, repo)


@admin_router.callback_query(F.data.startswith("adm:pmode:"), SuperAdminFilter())
async def cb_proactive_mode(
    callback: CallbackQuery,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
    redis_client: aioredis.Redis | None = None,
) -> None:
    parts = callback.data.split(":", 3)
    chat_id = _parse_cb_chat_id(callback.data)
    mode = parts[3] if len(parts) > 3 else None
    if chat_id is None or mode not in PROACTIVE_MODES:
        await callback.answer("参数解析失败", show_alert=True)
        return

    repo = chat_repo or default_chat_repo
    chat = await _get_chat_or_alert(callback, session, chat_id, repo)
    if not chat:
        return
    r = redis_client or get_redis_client()
    await set_chat_proactive_config(
        r, session, chat_id=chat_id, chat_repo=repo, proactive_mode=mode
    )
    await session.commit()

    await callback.answer(f"介入模式已设为：{PROACTIVE_MODES[mode]}")
    await _refresh_chat_menu(callback, session, chat_id, repo)


@admin_router.callback_query(F.data.startswith("adm:cfgmenu:"), SuperAdminFilter())
async def cb_advanced_config_menu(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
) -> None:
    await state.clear()
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer("参数解析失败", show_alert=True)
        return
    repo = chat_repo or default_chat_repo
    chat = await _get_chat_or_alert(callback, session, chat_id, repo)
    if not chat:
        return
    await _edit_panel(
        callback,
        "🔧 **主动讨论高级配置**\n\n点击配置项后直接发送新值，发送 /cancel 可取消：",
        _build_cfgmenu_keyboard(chat, chat_id),
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:cfg:"), SuperAdminFilter())
async def cb_advanced_config_input(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
) -> None:
    """进入某高级配置项的文本输入状态"""
    parts = callback.data.split(":", 3)
    chat_id = _parse_cb_chat_id(callback.data)
    key = parts[3] if len(parts) > 3 else None
    if chat_id is None or key not in ADVANCED_CONFIG_ITEMS:
        await callback.answer("参数解析失败", show_alert=True)
        return
    repo = chat_repo or default_chat_repo
    chat = await _get_chat_or_alert(callback, session, chat_id, repo)
    if not chat:
        return

    db_field, label, hint = ADVANCED_CONFIG_ITEMS[key]
    current = getattr(chat, db_field, None)

    await state.clear()
    await state.set_state(AdminPanelInputState.waiting_config_value)
    await state.update_data(panel_chat_id=chat_id, config_key=key)
    await _edit_panel(
        callback,
        f"🔧 **{label}**\n\n当前值：`{current if current is not None else '未设置'}`\n\n"
        f"{hint}\n发送 /cancel 可取消。",
        InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="🔙 返回", callback_data=f"adm:cfgmenu:{chat_id}")]
            ]
        ),
    )
    await callback.answer()


def _parse_config_value(key: str, raw: str):
    """解析高级配置或流控输入值；返回 (ok, 值或错误信息)。"""
    raw = raw.strip()
    if key == "quiet_hours":
        if raw in ("无", "none", "None", "NONE", ""):
            return True, None
        if QUIET_HOURS_RE.match(raw):
            return True, raw
        return False, "格式错误，应为 `HH:MM-HH:MM`（如 01:00-08:00）或发送 “无” 清除"
    if key == "daily_limit":
        try:
            f_val = float(raw)
        except ValueError:
            return False, "请输入非负数字"
        if f_val < 0:
            return False, "请输入非负数字"
        return True, int(f_val) if f_val.is_integer() else f_val
    try:
        val = int(raw)
    except ValueError:
        return False, "请输入整数"
    if val < 0:
        return False, "请输入非负整数"
    return True, val


@admin_router.message(
    AdminPanelInputState.waiting_config_value,
    SuperAdminFilter(),
    F.chat.type == "private",
    F.text,
)
async def handle_config_value_input(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
    redis_client: aioredis.Redis | None = None,
) -> None:
    bot = message.bot
    data = await state.get_data()
    chat_id = data.get("panel_chat_id")
    key = data.get("config_key")
    scope = data.get("config_scope", "proactive")
    if scope == "llm_hub":
        if key not in LLM_HUB_INPUT_FIELDS:
            await state.clear()
            await safe_send_message(bot, message.chat.id, "⚠️ 输入状态已失效，请重新操作。")
            return
        await handle_llm_hub_input(message, state, session)
        return
    items = AGENT_FLOW_CONTROL_ITEMS if scope == "agent_flow" else ADVANCED_CONFIG_ITEMS

    if not chat_id or key not in items:
        await state.clear()
        await safe_send_message(bot, message.chat.id, "⚠️ 输入状态已失效，请重新操作。")
        return

    ok, parsed = _parse_config_value(key, message.text or "")
    if not ok:
        await safe_send_message(
            bot,
            message.chat.id,
            f"❌ {parsed}\n请重新发送，或发送 /cancel 取消。",
            reply_to_message_id=message.message_id,
        )
        return  # 保持在输入状态，允许重试
    if scope == "agent_flow" and key == "max_concurrency" and parsed < 1:
        await safe_send_message(
            bot,
            message.chat.id,
            "❌ 并发数至少为 1\n请重新发送，或发送 /cancel 取消。",
            reply_to_message_id=message.message_id,
        )
        return  # 保持在输入状态，允许重试
    if scope == "agent_flow" and key in ("user_rate_limit_count", "user_rate_limit_window") and parsed < 1:
        _db_f, _label, _ = items[key]
        await safe_send_message(
            bot,
            message.chat.id,
            f"❌ {_label}至少为 1\n请重新发送，或发送 /cancel 取消。",
            reply_to_message_id=message.message_id,
        )
        return  # 保持在输入状态，允许重试

    db_field, label, _hint = items[key]
    repo = chat_repo or default_chat_repo

    if scope == "agent_flow":
        await repo.update_agent_flow_control(session, chat_id=chat_id, **{db_field: parsed})
    elif key == "quiet_hours" and parsed is None:
        # 清除免打扰时段
        await repo.update_proactive_config(session, chat_id=chat_id, proactive_quiet_hours=None)
    else:
        r = redis_client or get_redis_client()
        await set_chat_proactive_config(
            r, session, chat_id=chat_id, chat_repo=repo, **{db_field: parsed}
        )
    await session.commit()
    await state.clear()

    display = parsed if parsed is not None else "已清除"
    await safe_send_message(bot, message.chat.id, f"✅ **{label}** 已更新为 `{display}`。")
    chat = await repo.get_chat(session, chat_id)
    if chat:
        if scope == "agent_flow":
            menu_title = "🚦 **问答流控配置**"
            menu_keyboard = _build_flowctl_keyboard(chat, chat_id)
        else:
            menu_title = "🔧 **主动讨论高级配置**"
            menu_keyboard = _build_cfgmenu_keyboard(chat, chat_id)
        await bot.send_message(
            chat_id=message.chat.id,
            text=markdown_to_telegram_html(menu_title),
            parse_mode="HTML",
            reply_markup=menu_keyboard,
        )


@admin_router.callback_query(F.data.startswith("adm:reset_neg:"), SuperAdminFilter())
async def cb_reset_negative_feedback(
    callback: CallbackQuery,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
    redis_client: aioredis.Redis | None = None,
) -> None:
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer("参数解析失败", show_alert=True)
        return
    repo = chat_repo or default_chat_repo
    chat = await _get_chat_or_alert(callback, session, chat_id, repo)
    if not chat:
        return

    r = redis_client or get_redis_client()
    state_mgr = ProactiveStateManager(r)
    await state_mgr.clear_penalty_and_negative_feedbacks(chat_id)
    await repo.reset_negative_feedback(session, chat_id)
    await session.commit()

    await callback.answer("负反馈计数与惩罚静默已重置")
    chat = await repo.get_chat(session, chat_id)
    if chat:
        await _edit_panel(
            callback,
            "🔧 **主动讨论高级配置**",
            _build_cfgmenu_keyboard(chat, chat_id),
        )
