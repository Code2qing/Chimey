"""超管私聊控制台：⚙️ 全局配置中心回调与 FSM 文本输入处理器。"""

import html
import logging
from datetime import UTC, datetime, timedelta

from aiogram import F
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from src.bot.filters.admin import SuperAdminFilter
from src.bot.handlers.admin import admin_router
from src.bot.states import AdminGlobalConfigInputState
from src.bot.utils.sender import safe_send_message
from src.db.repositories import chunk_repo as default_chunk_repo
from src.db.repositories.llm import LLMRepository
from src.db.repositories.llm import llm_repo as default_llm_repo
from src.db.repositories.tts import TTSRepository
from src.db.repositories.tts import tts_repo as default_tts_repo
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
from .providers import _load_llmhub_panel, _refresh_llmhub_panel
from .tts_hub import _load_ttshub_panel, _refresh_ttshub
from .utils import _edit_panel, _send_panel_message

logger = logging.getLogger("chimey.admin.global_config")


def _extract_tail_key(data: str | None) -> str:
    parts = (data or "").split(":", 3)
    return parts[3] if len(parts) > 3 else ""


async def _try_delete_secret_message(message: Message) -> None:
    """敏感 API Key 输入后尽力撤回原消息，避免明文长期滞留私聊记录。"""
    try:
        await message.delete()
    except Exception:
        pass


async def _load_retrieval_stats_safe(
    session_factory: SessionFactory | None,
    store: GlobalConfigStore,
) -> tuple[int, int] | None:
    if session_factory is None:
        return None
    days = store.get().embedding_recent_days
    cutoff = datetime.now(UTC) - timedelta(days=days) if (days is not None and days > 0) else None
    try:
        async with session_factory() as session:
            return await default_chunk_repo.count_embedding_stats(session, cutoff_time=cutoff)
    except Exception:
        return None


async def _refresh_category_panel(
    callback: CallbackQuery,
    category: str,
    store: GlobalConfigStore,
    session_factory: SessionFactory | None = None,
    prefix: str = "",
) -> None:
    stats = await _load_retrieval_stats_safe(session_factory, store) if category == "retrieval" else None
    text = _render_gcfg_category_text(category, store, retrieval_stats=stats)
    if prefix:
        text = f"{prefix}\n\n{text}"
    await _edit_panel(
        callback,
        text,
        _build_gcfg_category_keyboard(category, store),
        is_html=True,
    )


def _build_host_fallback_keyboard(callback_data: str, label: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=f"🔙 返回{label}", callback_data=callback_data)]]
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
    session_factory: SessionFactory | None = None,
    config_store: GlobalConfigStore = global_config_store,
    llm_repository: LLMRepository = default_llm_repo,
    tts_repository: TTSRepository = default_tts_repo,
) -> None:
    """进入全局配置指定分类详情面板（host_direct 分类自动重定向至宿主业务中心）。"""
    await state.clear()
    category = _extract_tail_key(callback.data)
    meta = GLOBAL_CONFIG_CATEGORIES.get(category)
    if meta is None:
        await callback.answer("未知的配置分类", show_alert=True)
        return
    if meta.host_direct and category == "llm":
        if session_factory is None:
            await callback.answer("请从「🌐 模型与供应商」中心进入配置", show_alert=True)
            return
        await _refresh_llmhub_panel(
            callback,
            session_factory,
            llm_repository,
            llm_timeout=config_store.get().llm_timeout,
        )
        await callback.answer()
        return
    if meta.host_direct and category == "tts":
        if session_factory is None:
            await callback.answer("请从「🔊 语音与 TTS」中心进入配置", show_alert=True)
            return
        await _refresh_ttshub(
            callback,
            session_factory,
            tts_repository,
            tts_timeout=config_store.get().tts_timeout,
        )
        await callback.answer()
        return
    await _refresh_category_panel(callback, category, config_store, session_factory=session_factory)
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
    await _refresh_category_panel(callback, spec.category, config_store, session_factory=session_factory)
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
    await _refresh_category_panel(callback, spec.category, config_store, session_factory=session_factory)
    next_disp = _format_scalar_value(spec, next_val, short=True)
    await callback.answer(f"{spec.label}已切换为：{next_disp}")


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
    llm_repository: LLMRepository = default_llm_repo,
    tts_repository: TTSRepository = default_tts_repo,
) -> None:
    """将指定全局配置项恢复为代码内置默认值。"""
    await state.clear()
    key = _extract_tail_key(callback.data)
    spec = GLOBAL_CONFIG_SPECS.get(key)
    if spec is None:
        await callback.answer("未知的配置项", show_alert=True)
        return
    await config_store.reset_value(session_factory, spec.key)
    meta = GLOBAL_CONFIG_CATEGORIES.get(spec.category)
    if meta and meta.host_direct and spec.category == "llm":
        try:
            await _refresh_llmhub_panel(
                callback,
                session_factory,
                llm_repository,
                llm_timeout=config_store.get().llm_timeout,
            )
        except Exception as exc:
            logger.warning("恢复 %s 后刷新模型与供应商中心面板失败：%s", spec.key, exc)
            await _edit_panel(
                callback,
                f"✅ <b>{html.escape(spec.label)}</b> 已恢复默认值，请点击下方按钮返回。",
                _build_host_fallback_keyboard("adm:llmhub", "模型与供应商"),
                is_html=True,
            )
    elif meta and meta.host_direct and spec.category == "tts":
        try:
            await _refresh_ttshub(
                callback,
                session_factory,
                tts_repository,
                tts_timeout=config_store.get().tts_timeout,
            )
        except Exception as exc:
            logger.warning("恢复 %s 后刷新 TTS 中心面板失败：%s", spec.key, exc)
            await _edit_panel(
                callback,
                f"✅ <b>{html.escape(spec.label)}</b> 已恢复默认值，请点击下方按钮返回。",
                _build_host_fallback_keyboard("adm:ttshub", "语音与 TTS"),
                is_html=True,
            )
    else:
        await _refresh_category_panel(callback, spec.category, config_store, session_factory=session_factory)
    await callback.answer(f"{spec.label}已恢复默认值")


async def _send_gcfg_saved_feedback(
    message: Message,
    spec: ConfigSpec,
    saved_value: object,
    store: GlobalConfigStore,
    session_factory: SessionFactory,
    llm_repository: LLMRepository = default_llm_repo,
    tts_repository: TTSRepository = default_tts_repo,
) -> None:
    disp = html.escape(_format_scalar_value(spec, saved_value, short=False))
    secret_tip = "（原输入消息已尝试自动撤回）" if spec.is_secret else ""
    extra_tip = ""
    if spec.key == "embedding_model" and saved_value:
        extra_tip = "\n⚠️ 若更换了不同的 Embedding 模型，旧向量空间与新模型不兼容，可点击下方「🧹 清空存量向量」让后台按新模型重算。"
    await _send_panel_message(
        message.bot,
        message.chat.id,
        f"✅ <b>{html.escape(spec.label)}</b> 已更新为 <code>{disp}</code>{secret_tip}。{extra_tip}",
        is_html=True,
    )
    meta = GLOBAL_CONFIG_CATEGORIES.get(spec.category)
    if meta and meta.host_direct and spec.category == "llm":
        try:
            panel_text, panel_kb = await _load_llmhub_panel(
                session_factory,
                llm_repository,
                llm_timeout=store.get().llm_timeout,
            )
        except Exception as exc:
            logger.warning("保存 %s 后加载模型与供应商中心面板失败：%s", spec.key, exc)
            panel_text = "⚠️ 模型与供应商面板刷新失败，请点击下方按钮返回。"
            panel_kb = _build_host_fallback_keyboard("adm:llmhub", "模型与供应商")
        await _send_panel_message(
            message.bot,
            message.chat.id,
            panel_text,
            reply_markup=panel_kb,
            is_html=True,
        )
        return
    if meta and meta.host_direct and spec.category == "tts":
        try:
            panel_text, panel_kb = await _load_ttshub_panel(
                session_factory,
                tts_repository,
                tts_timeout=store.get().tts_timeout,
            )
        except Exception as exc:
            logger.warning("保存 %s 后加载 TTS 中心面板失败：%s", spec.key, exc)
            panel_text = "⚠️ 语音与 TTS 面板刷新失败，请点击下方按钮返回。"
            panel_kb = _build_host_fallback_keyboard("adm:ttshub", "语音与 TTS")
        await _send_panel_message(
            message.bot,
            message.chat.id,
            panel_text,
            reply_markup=panel_kb,
            is_html=True,
        )
        return
    stats = await _load_retrieval_stats_safe(session_factory, store) if spec.category == "retrieval" else None
    await _send_panel_message(
        message.bot,
        message.chat.id,
        _render_gcfg_category_text(spec.category, store, retrieval_stats=stats),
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
    llm_repository: LLMRepository = default_llm_repo,
    tts_repository: TTSRepository = default_tts_repo,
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
    await _send_gcfg_saved_feedback(
        message,
        spec,
        saved_value,
        config_store,
        session_factory=session_factory,
        llm_repository=llm_repository,
        tts_repository=tts_repository,
    )
