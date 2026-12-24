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
from src.i18n import resolve_admin_locale, t
from src.services.global_config import GlobalConfigStore, global_config_store
from src.services.global_config_i18n import get_spec_label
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
from .panel import _refresh_live_bot_commands_safe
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
    *,
    locale: str | None = None,
) -> None:
    eff_locale = locale or resolve_admin_locale(callback, config_store=store)
    stats = await _load_retrieval_stats_safe(session_factory, store) if category == "retrieval" else None
    text = _render_gcfg_category_text(category, store, retrieval_stats=stats, locale=eff_locale)
    if prefix:
        text = f"{prefix}\n\n{text}"
    await _edit_panel(
        callback,
        text,
        _build_gcfg_category_keyboard(category, store, locale=eff_locale),
        is_html=True,
    )


def _build_host_fallback_keyboard(
    callback_data: str, label: str, *, locale: str | None = None
) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=t("gcfg.btn.back_parent", locale, label=label), callback_data=callback_data)]
        ]
    )


@admin_router.callback_query(F.data == "adm:gcfg", SuperAdminFilter())
async def cb_gcfg_root(
    callback: CallbackQuery,
    state: FSMContext,
    config_store: GlobalConfigStore = global_config_store,
) -> None:
    """进入「⚙️ 全局配置」首页。"""
    await state.clear()
    locale = resolve_admin_locale(callback, config_store=config_store)
    await _edit_panel(
        callback,
        _render_gcfg_root_text(config_store, locale=locale),
        _build_gcfg_root_keyboard(locale=locale),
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
    locale = resolve_admin_locale(callback, config_store=config_store)
    category = _extract_tail_key(callback.data)
    meta = GLOBAL_CONFIG_CATEGORIES.get(category)
    if meta is None:
        await callback.answer(t("gcfg.err.unknown_cat", locale), show_alert=True)
        return
    if meta.host_direct and category == "llm":
        if session_factory is None:
            await callback.answer(t("gcfg.err.open_llmhub", locale), show_alert=True)
            return
        await _refresh_llmhub_panel(
            callback,
            session_factory,
            llm_repository,
            llm_timeout=config_store.get().llm_timeout,
            locale=locale,
        )
        await callback.answer()
        return
    if meta.host_direct and category == "tts":
        if session_factory is None:
            await callback.answer(t("gcfg.err.open_ttshub", locale), show_alert=True)
            return
        await _refresh_ttshub(
            callback,
            session_factory,
            tts_repository,
            tts_timeout=config_store.get().tts_timeout,
            locale=locale,
        )
        await callback.answer()
        return
    await _refresh_category_panel(
        callback, category, config_store, session_factory=session_factory, locale=locale
    )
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
    locale = resolve_admin_locale(callback, config_store=config_store)
    key = _extract_tail_key(callback.data)
    spec = GLOBAL_CONFIG_SPECS.get(key)
    if spec is None or spec.value_type != "bool":
        await callback.answer(t("gcfg.err.param", locale), show_alert=True)
        return
    new_val = await config_store.toggle_bool(session_factory, spec.key)
    await _refresh_category_panel(
        callback, spec.category, config_store, session_factory=session_factory, locale=locale
    )
    state_str = t("common.status.on", locale) if new_val else t("common.status.off", locale)
    await callback.answer(
        t("gcfg.toast.toggled", locale, label=get_spec_label(spec, locale), state=state_str)
    )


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
        locale = resolve_admin_locale(callback, config_store=config_store)
        await callback.answer(t("gcfg.err.param", locale), show_alert=True)
        return
    next_val = await config_store.cycle_choice(session_factory, spec.key)
    if spec.key == "default_language":
        await _refresh_live_bot_commands_safe(getattr(callback, "bot", None))
    locale = resolve_admin_locale(callback, config_store=config_store)
    await _refresh_category_panel(
        callback, spec.category, config_store, session_factory=session_factory, locale=locale
    )
    next_disp = _format_scalar_value(spec, next_val, short=True, locale=locale)
    await callback.answer(
        t("gcfg.toast.cycled", locale, label=get_spec_label(spec, locale), val=next_disp)
    )


@admin_router.callback_query(F.data.startswith("adm:gc:e:"), SuperAdminFilter())
async def cb_gcfg_edit_start(
    callback: CallbackQuery,
    state: FSMContext,
    config_store: GlobalConfigStore = global_config_store,
) -> None:
    """进入单个全局配置项的文本输入状态。"""
    locale = resolve_admin_locale(callback, config_store=config_store)
    key = _extract_tail_key(callback.data)
    spec = GLOBAL_CONFIG_SPECS.get(key)
    if spec is None:
        await callback.answer(t("gcfg.err.unknown_key", locale), show_alert=True)
        return
    await state.clear()
    await state.set_state(AdminGlobalConfigInputState.waiting_value)
    await state.update_data(global_config_key=spec.key)
    await _edit_panel(
        callback,
        _render_gcfg_edit_text(spec, config_store, locale=locale),
        _build_gcfg_edit_keyboard(spec, config_store, locale=locale),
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
        locale = resolve_admin_locale(callback, config_store=config_store)
        await callback.answer(t("gcfg.err.unknown_key", locale), show_alert=True)
        return
    await config_store.reset_value(session_factory, spec.key)
    if spec.key == "default_language":
        await _refresh_live_bot_commands_safe(getattr(callback, "bot", None))
    locale = resolve_admin_locale(callback, config_store=config_store)
    spec_label = get_spec_label(spec, locale)
    meta = GLOBAL_CONFIG_CATEGORIES.get(spec.category)
    if meta and meta.host_direct and spec.category == "llm":
        try:
            await _refresh_llmhub_panel(
                callback,
                session_factory,
                llm_repository,
                llm_timeout=config_store.get().llm_timeout,
                locale=locale,
            )
        except Exception as exc:
            logger.warning("恢复 %s 后刷新模型与供应商中心面板失败：%s", spec.key, exc)
            await _edit_panel(
                callback,
                t("gcfg.reset.fallback", locale, label=html.escape(spec_label)),
                _build_host_fallback_keyboard("adm:llmhub", t("gcfg.cat.llm.parent", locale), locale=locale),
                is_html=True,
            )
    elif meta and meta.host_direct and spec.category == "tts":
        try:
            await _refresh_ttshub(
                callback,
                session_factory,
                tts_repository,
                tts_timeout=config_store.get().tts_timeout,
                locale=locale,
            )
        except Exception as exc:
            logger.warning("恢复 %s 后刷新 TTS 中心面板失败：%s", spec.key, exc)
            await _edit_panel(
                callback,
                t("gcfg.reset.fallback", locale, label=html.escape(spec_label)),
                _build_host_fallback_keyboard("adm:ttshub", t("gcfg.cat.tts.parent", locale), locale=locale),
                is_html=True,
            )
    else:
        await _refresh_category_panel(
            callback, spec.category, config_store, session_factory=session_factory, locale=locale
        )
    await callback.answer(t("gcfg.toast.reset", locale, label=spec_label))


async def _send_gcfg_saved_feedback(
    message: Message,
    spec: ConfigSpec,
    saved_value: object,
    store: GlobalConfigStore,
    session_factory: SessionFactory,
    llm_repository: LLMRepository = default_llm_repo,
    tts_repository: TTSRepository = default_tts_repo,
    *,
    locale: str | None = None,
) -> None:
    eff_locale = locale or resolve_admin_locale(message, config_store=store)
    spec_label = get_spec_label(spec, eff_locale)
    disp = html.escape(_format_scalar_value(spec, saved_value, short=False, locale=eff_locale))
    secret_tip = t("gcfg.saved.secret_tip", eff_locale) if spec.is_secret else ""
    extra_tip = (
        t("gcfg.saved.embed_model_tip", eff_locale)
        if spec.key == "embedding_model" and saved_value
        else ""
    )
    await _send_panel_message(
        message.bot,
        message.chat.id,
        t(
            "gcfg.saved.msg",
            eff_locale,
            label=html.escape(spec_label),
            value=disp,
            secret_tip=secret_tip,
            extra_tip=extra_tip,
        ),
        is_html=True,
    )
    meta = GLOBAL_CONFIG_CATEGORIES.get(spec.category)
    if meta and meta.host_direct and spec.category == "llm":
        try:
            panel_text, panel_kb = await _load_llmhub_panel(
                session_factory,
                llm_repository,
                llm_timeout=store.get().llm_timeout,
                locale=eff_locale,
            )
        except Exception as exc:
            logger.warning("保存 %s 后加载模型与供应商中心面板失败：%s", spec.key, exc)
            panel_text = t("gcfg.saved.llmhub_fail", eff_locale)
            panel_kb = _build_host_fallback_keyboard(
                "adm:llmhub", t("gcfg.cat.llm.parent", eff_locale), locale=eff_locale
            )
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
                locale=eff_locale,
            )
        except Exception as exc:
            logger.warning("保存 %s 后加载 TTS 中心面板失败：%s", spec.key, exc)
            panel_text = t("gcfg.saved.ttshub_fail", eff_locale)
            panel_kb = _build_host_fallback_keyboard(
                "adm:ttshub", t("gcfg.cat.tts.parent", eff_locale), locale=eff_locale
            )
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
        _render_gcfg_category_text(spec.category, store, retrieval_stats=stats, locale=eff_locale),
        reply_markup=_build_gcfg_category_keyboard(spec.category, store, locale=eff_locale),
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
    locale = resolve_admin_locale(message, config_store=config_store)
    data = await state.get_data()
    key = data.get("global_config_key")
    spec = GLOBAL_CONFIG_SPECS.get(key) if isinstance(key, str) else None
    if spec is None:
        await state.clear()
        await safe_send_message(
            message.bot, message.chat.id, t("adm.err.state_expired", locale), parse_mode=None
        )
        return

    raw_text = message.text or ""
    if spec.is_secret:
        await _try_delete_secret_message(message)

    try:
        saved_value = await config_store.set_raw_value(
            session_factory, spec.key, raw_text, locale=locale
        )
    except GlobalConfigValidationError as exc:
        await safe_send_message(
            message.bot,
            message.chat.id,
            t("adm.err.retry_or_cancel", locale, error=exc),
            reply_to_message_id=None if spec.is_secret else message.message_id,
            parse_mode=None,
        )
        return

    await state.clear()
    new_locale = resolve_admin_locale(message, config_store=config_store)
    await _send_gcfg_saved_feedback(
        message,
        spec,
        saved_value,
        config_store,
        session_factory=session_factory,
        llm_repository=llm_repository,
        tts_repository=tts_repository,
        locale=new_locale,
    )
