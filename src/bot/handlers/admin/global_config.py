"""超管私聊控制台：⚙️ 全局运行期配置中心回调与 FSM 文本输入处理器。"""

import html

from aiogram import F
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from src.bot.filters.admin import SuperAdminFilter
from src.bot.handlers.admin import admin_router
from src.bot.states import AdminGlobalConfigInputState
from src.bot.utils.sender import safe_send_message
from src.db.session import SessionFactory
from src.services.global_config import GlobalConfigStore, global_config_store
from src.services.global_config_schema import (
    GLOBAL_CONFIG_CATEGORIES,
    GLOBAL_CONFIG_SPECS,
    ConfigSpec,
    GlobalConfigValidationError,
)

from .global_config_keyboards import (
    _build_gcfg_category_keyboard,
    _build_gcfg_edit_keyboard,
    _build_gcfg_root_keyboard,
    _format_scalar_value,
    _render_gcfg_category_text,
    _render_gcfg_edit_text,
    _render_gcfg_root_text,
)
from .utils import _edit_panel, _send_panel_message


def _extract_tail_key(data: str | None) -> str:
    parts = (data or "").split(":", 3)
    return parts[3] if len(parts) > 3 else ""


async def _try_delete_secret_message(message: Message) -> None:
    """敏感 API Key 输入后尽力撤回原消息，避免明文长期滞留私聊记录。"""
    try:
        await message.delete()
    except Exception:
        pass


async def _refresh_category_panel(
    callback: CallbackQuery,
    category: str,
    store: GlobalConfigStore,
) -> None:
    await _edit_panel(
        callback,
        _render_gcfg_category_text(category, store),
        _build_gcfg_category_keyboard(category, store),
        is_html=True,
    )


@admin_router.callback_query(F.data == "adm:gcfg", SuperAdminFilter())
async def cb_gcfg_root(
    callback: CallbackQuery,
    state: FSMContext,
    config_store: GlobalConfigStore = global_config_store,
) -> None:
    """进入「⚙️ 全局配置」首页。"""
    await state.clear()
    await _edit_panel(
        callback,
        _render_gcfg_root_text(config_store),
        _build_gcfg_root_keyboard(),
        is_html=True,
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:gc:c:"), SuperAdminFilter())
async def cb_gcfg_category(
    callback: CallbackQuery,
    state: FSMContext,
    config_store: GlobalConfigStore = global_config_store,
) -> None:
    """进入全局配置指定分类详情面板。"""
    await state.clear()
    category = _extract_tail_key(callback.data)
    if category not in GLOBAL_CONFIG_CATEGORIES:
        await callback.answer("未知的配置分类", show_alert=True)
        return
    await _refresh_category_panel(callback, category, config_store)
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:gc:t:"), SuperAdminFilter())
async def cb_gcfg_toggle(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    config_store: GlobalConfigStore = global_config_store,
) -> None:
    """一键切换布尔型全局配置开关。"""
    await state.clear()
    key = _extract_tail_key(callback.data)
    spec = GLOBAL_CONFIG_SPECS.get(key)
    if spec is None or spec.value_type != "bool":
        await callback.answer("参数错误", show_alert=True)
        return
    new_val = await config_store.toggle_bool(session_factory, spec.key)
    await _refresh_category_panel(callback, spec.category, config_store)
    await callback.answer(f"{spec.label}已{'开启' if new_val else '关闭'}")


@admin_router.callback_query(F.data.startswith("adm:gc:y:"), SuperAdminFilter())
async def cb_gcfg_cycle(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    config_store: GlobalConfigStore = global_config_store,
) -> None:
    """一键循环切换枚举型全局配置项。"""
    await state.clear()
    key = _extract_tail_key(callback.data)
    spec = GLOBAL_CONFIG_SPECS.get(key)
    if spec is None or spec.value_type != "choice" or not spec.choices:
        await callback.answer("参数错误", show_alert=True)
        return
    next_val = await config_store.cycle_choice(session_factory, spec.key)
    await _refresh_category_panel(callback, spec.category, config_store)
    await callback.answer(f"{spec.label}已切换为：{next_val}")


@admin_router.callback_query(F.data.startswith("adm:gc:e:"), SuperAdminFilter())
async def cb_gcfg_edit_start(
    callback: CallbackQuery,
    state: FSMContext,
    config_store: GlobalConfigStore = global_config_store,
) -> None:
    """进入单个全局配置项的文本输入状态。"""
    key = _extract_tail_key(callback.data)
    spec = GLOBAL_CONFIG_SPECS.get(key)
    if spec is None:
        await callback.answer("未知的配置项", show_alert=True)
        return
    await state.clear()
    await state.set_state(AdminGlobalConfigInputState.waiting_value)
    await state.update_data(global_config_key=spec.key)
    await _edit_panel(
        callback,
        _render_gcfg_edit_text(spec, config_store),
        _build_gcfg_edit_keyboard(spec, config_store),
        is_html=True,
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:gc:r:"), SuperAdminFilter())
async def cb_gcfg_reset(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    config_store: GlobalConfigStore = global_config_store,
) -> None:
    """将指定全局配置项恢复为代码内置默认值。"""
    await state.clear()
    key = _extract_tail_key(callback.data)
    spec = GLOBAL_CONFIG_SPECS.get(key)
    if spec is None:
        await callback.answer("未知的配置项", show_alert=True)
        return
    await config_store.reset_value(session_factory, spec.key)
    await _refresh_category_panel(callback, spec.category, config_store)
    await callback.answer(f"{spec.label}已恢复默认值")


async def _send_gcfg_saved_feedback(
    message: Message,
    spec: ConfigSpec,
    saved_value: object,
    store: GlobalConfigStore,
) -> None:
    disp = html.escape(_format_scalar_value(spec, saved_value, short=False))
    secret_tip = "（原输入消息已尝试自动撤回）" if spec.is_secret else ""
    await _send_panel_message(
        message.bot,
        message.chat.id,
        f"✅ <b>{html.escape(spec.label)}</b> 已更新为 <code>{disp}</code>{secret_tip}。",
        is_html=True,
    )
    await _send_panel_message(
        message.bot,
        message.chat.id,
        _render_gcfg_category_text(spec.category, store),
        reply_markup=_build_gcfg_category_keyboard(spec.category, store),
        is_html=True,
    )


@admin_router.message(
    AdminGlobalConfigInputState.waiting_value,
    SuperAdminFilter(),
    F.chat.type == "private",
    F.text,
)
async def handle_gcfg_value_input(
    message: Message,
    state: FSMContext,
    session_factory: SessionFactory,
    config_store: GlobalConfigStore = global_config_store,
) -> None:
    """处理超管在私聊中提交的全局配置文本输入（校验、加密落库、刷新内存快照）。"""
    data = await state.get_data()
    key = data.get("global_config_key")
    spec = GLOBAL_CONFIG_SPECS.get(key) if isinstance(key, str) else None
    if spec is None:
        await state.clear()
        await safe_send_message(
            message.bot, message.chat.id, "⚠️ 输入状态已失效，请重新操作。", parse_mode=None
        )
        return

    raw_text = message.text or ""
    if spec.is_secret:
        await _try_delete_secret_message(message)

    try:
        saved_value = await config_store.set_raw_value(session_factory, spec.key, raw_text)
    except GlobalConfigValidationError as exc:
        await safe_send_message(
            message.bot,
            message.chat.id,
            f"❌ {exc}\n请重新发送，或发送 /cancel 取消。",
            reply_to_message_id=None if spec.is_secret else message.message_id,
            parse_mode=None,
        )
        return

    await state.clear()
    await _send_gcfg_saved_feedback(message, spec, saved_value, config_store)
