"""超管私聊控制台：🎙️ TTS 音色详情、属性切换、删除确认与试听预览回调处理器。"""

import html
import logging
from typing import Any

from aiogram import F
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)

from src.bot.filters.admin import SuperAdminFilter
from src.bot.handlers.admin import admin_router
from src.bot.states import AdminTTSInputState
from src.db.repositories.tts import GLOBAL_TTS_CHAT_ID, TTSRepository
from src.db.repositories.tts import tts_repo as default_tts_repo
from src.db.session import SessionFactory
from src.i18n import resolve_admin_locale, t
from src.services.tts import (
    EMOTION_SYNTAX_LABELS,
    SUPPORTED_AUDIO_FORMATS,
    TTSError,
    tts_service,
)

from .tts_keyboards import (
    _build_tts_provider_keyboard,
    _build_tts_voice_keyboard,
    _build_ttshub_keyboard,
    _render_tts_provider_text,
    _render_tts_voice_text,
    _render_ttshub_text,
    _tts_syntax_label,
)
from .utils import _build_confirm_keyboard, _edit_panel, _parse_cb_entity_id

logger = logging.getLogger("chimey.admin.tts")

_TTS_SYNTAX_ORDER = tuple(EMOTION_SYNTAX_LABELS.keys())
_VOICE_EDIT_FIELDS = ("name", "model", "voice_id", "speed", "price")


async def clear_tts_state_safe(state: FSMContext | None) -> None:
    if state is not None:
        await state.clear()


async def send_tts_voice_preview(
    callback: CallbackQuery,
    voice: Any,
    title_prefix: str | None = None,
    *,
    locale: str | None = None,
) -> None:
    """复用的试听合成与语音发送逻辑（捕获 TTS 与 Telegram 异常并反馈给管理员）。"""
    if callback.message is None:
        return
    eff_locale = locale or resolve_admin_locale(callback)
    eff_title = title_prefix or t("admin_tts.preview.default_title", eff_locale)
    try:
        audio = await tts_service.synthesize_preview(voice, locale=eff_locale)
        voice_file = BufferedInputFile(audio.audio_bytes, filename=f"preview.{audio.file_ext}")
        caption = t(
            "admin_tts.preview.caption",
            eff_locale,
            title=html.escape(eff_title),
            name=html.escape(voice.display_name),
            model=html.escape(voice.model_key),
            elapsed=f"{audio.elapsed_seconds:.2f}",
        )
        await callback.bot.send_voice(
            chat_id=callback.message.chat.id, voice=voice_file, caption=caption, parse_mode="HTML"
        )
    except (TTSError, TelegramBadRequest) as exc:
        await callback.bot.send_message(
            chat_id=callback.message.chat.id,
            text=t("admin_tts.preview.fail", eff_locale, error=exc),
            parse_mode=None,
        )
    except Exception as exc:
        logger.warning("TTS 试听异常 (voice_id=%s): %s", getattr(voice, "id", None), exc)
        await callback.bot.send_message(
            chat_id=callback.message.chat.id,
            text=t("admin_tts.preview.exc", eff_locale, error=exc),
            parse_mode=None,
        )


async def _refresh_voice_detail(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    repo: TTSRepository,
    voice_id: int,
    *,
    locale: str | None = None,
) -> bool:
    eff_locale = locale or resolve_admin_locale(callback)
    async with session_factory() as session:
        voice = await repo.get_voice(session, voice_id)
        global_cfg = await repo.get_chat_config(session, GLOBAL_TTS_CHAT_ID)
        if voice is None:
            return False
        is_default = bool(global_cfg and global_cfg.voice_id == voice.id)
        text = _render_tts_voice_text(voice, is_default, locale=eff_locale)
        kb = _build_tts_voice_keyboard(voice, is_default, locale=eff_locale)
    await _edit_panel(callback, text, kb, is_html=True)
    return True


@admin_router.callback_query(F.data.startswith("adm:ttsvoiceadd:"), SuperAdminFilter())
async def cb_tts_voice_add_start(callback: CallbackQuery, state: FSMContext) -> None:
    locale = resolve_admin_locale(callback)
    pid = _parse_cb_entity_id(callback.data)
    if pid is None:
        await callback.answer(t("admin_tts.err.param", locale), show_alert=True)
        return
    await state.clear()
    await state.set_state(AdminTTSInputState.waiting_input)
    await state.update_data(tts_action="add_voice", entity_id=pid)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=t("admin_tts.picker.btn_back", locale), callback_data=f"adm:ttsprov:{pid}")]
        ]
    )
    await _edit_panel(callback, t("admin_tts.add_voice.prompt", locale), kb, is_html=True)
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:ttsvoice:"), SuperAdminFilter())
async def cb_tts_voice_detail(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    tts_repository: TTSRepository = default_tts_repo,
) -> None:
    await state.clear()
    locale = resolve_admin_locale(callback)
    vid = _parse_cb_entity_id(callback.data)
    if vid is None:
        await callback.answer(t("admin_tts.err.param", locale), show_alert=True)
        return
    ok = await _refresh_voice_detail(callback, session_factory, tts_repository, vid, locale=locale)
    await callback.answer(
        "" if ok else t("admin_tts.err.voice_missing", locale), show_alert=not ok
    )


@admin_router.callback_query(F.data.startswith("adm:ttsvoiceedit:"), SuperAdminFilter())
async def cb_tts_voice_edit_start(callback: CallbackQuery, state: FSMContext) -> None:
    locale = resolve_admin_locale(callback)
    parts = (callback.data or "").split(":", 3)
    vid = _parse_cb_entity_id(callback.data)
    if vid is None or len(parts) < 4 or parts[3] not in _VOICE_EDIT_FIELDS:
        await callback.answer(t("admin_tts.err.param", locale), show_alert=True)
        return
    field = parts[3]
    label = t(f"admin_tts.voice_edit.{field}.label", locale)
    hint = t(f"admin_tts.voice_edit.{field}.hint", locale)
    await state.clear()
    await state.set_state(AdminTTSInputState.waiting_input)
    await state.update_data(tts_action=f"edit_voice_{field}", entity_id=vid)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=t("admin_tts.picker.btn_back", locale), callback_data=f"adm:ttsvoice:{vid}")]
        ]
    )
    await _edit_panel(
        callback,
        t("admin_tts.edit.prompt", locale, label=html.escape(label), hint=hint),
        kb,
        is_html=True,
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:ttsvoicesyntax:"), SuperAdminFilter())
async def cb_tts_voice_toggle_syntax(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    state: FSMContext | None = None,
    tts_repository: TTSRepository = default_tts_repo,
) -> None:
    await clear_tts_state_safe(state)
    locale = resolve_admin_locale(callback)
    vid = _parse_cb_entity_id(callback.data)
    if vid is None:
        await callback.answer(t("admin_tts.err.param", locale), show_alert=True)
        return
    next_syntax: str | None = None
    async with session_factory.begin() as session:
        voice = await tts_repository.get_voice(session, vid)
        if voice is not None:
            idx = (
                _TTS_SYNTAX_ORDER.index(voice.emotion_syntax)
                if voice.emotion_syntax in _TTS_SYNTAX_ORDER
                else 0
            )
            next_syntax = _TTS_SYNTAX_ORDER[(idx + 1) % len(_TTS_SYNTAX_ORDER)]
            await tts_repository.update_voice(session, vid, emotion_syntax=next_syntax)
    if next_syntax is None:
        await callback.answer(t("admin_tts.err.voice_missing", locale), show_alert=True)
        return
    await _refresh_voice_detail(callback, session_factory, tts_repository, vid, locale=locale)
    await callback.answer(
        t("admin_tts.toast.syntax_switched", locale, label=_tts_syntax_label(next_syntax, locale))
    )


@admin_router.callback_query(F.data.startswith("adm:ttsvoicefmt:"), SuperAdminFilter())
async def cb_tts_voice_cycle_format(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    state: FSMContext | None = None,
    tts_repository: TTSRepository = default_tts_repo,
) -> None:
    await clear_tts_state_safe(state)
    locale = resolve_admin_locale(callback)
    vid = _parse_cb_entity_id(callback.data)
    if vid is None:
        await callback.answer(t("admin_tts.err.param", locale), show_alert=True)
        return
    next_fmt: str | None = None
    async with session_factory.begin() as session:
        voice = await tts_repository.get_voice(session, vid)
        if voice is not None:
            idx = (
                SUPPORTED_AUDIO_FORMATS.index(voice.response_format)
                if voice.response_format in SUPPORTED_AUDIO_FORMATS
                else 0
            )
            next_fmt = SUPPORTED_AUDIO_FORMATS[(idx + 1) % len(SUPPORTED_AUDIO_FORMATS)]
            await tts_repository.update_voice(session, vid, response_format=next_fmt)
    if next_fmt is None:
        await callback.answer(t("admin_tts.err.voice_missing", locale), show_alert=True)
        return
    await _refresh_voice_detail(callback, session_factory, tts_repository, vid, locale=locale)
    await callback.answer(t("admin_tts.toast.fmt_switched", locale, fmt=next_fmt))


@admin_router.callback_query(F.data.startswith("adm:ttsvoicetest:"), SuperAdminFilter())
async def cb_tts_voice_preview(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    state: FSMContext | None = None,
    tts_repository: TTSRepository = default_tts_repo,
) -> None:
    await clear_tts_state_safe(state)
    locale = resolve_admin_locale(callback)
    vid = _parse_cb_entity_id(callback.data)
    if vid is None or callback.message is None:
        await callback.answer(t("admin_tts.err.param", locale), show_alert=True)
        return
    async with session_factory() as session:
        voice = await tts_repository.get_voice(session, vid)
    if voice is None:
        await callback.answer(t("admin_tts.err.voice_missing", locale), show_alert=True)
        return
    await callback.answer(t("admin_tts.preview.synthesizing", locale))
    await send_tts_voice_preview(
        callback,
        voice,
        title_prefix=t("admin_tts.preview.default_title", locale),
        locale=locale,
    )


@admin_router.callback_query(F.data.startswith("adm:ttsvoicedel:"), SuperAdminFilter())
async def cb_tts_voice_del_confirm(
    callback: CallbackQuery, state: FSMContext | None = None
) -> None:
    await clear_tts_state_safe(state)
    locale = resolve_admin_locale(callback)
    vid = _parse_cb_entity_id(callback.data)
    if vid is None:
        await callback.answer(t("admin_tts.err.param", locale), show_alert=True)
        return
    kb = _build_confirm_keyboard(
        t("admin_tts.btn.confirm_del", locale),
        f"adm:ttsvoicedelok:{vid}",
        f"adm:ttsvoice:{vid}",
        locale=locale,
    )
    await _edit_panel(callback, t("admin_tts.del_voice.confirm", locale), kb, is_html=True)
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:ttsvoicedelok:"), SuperAdminFilter())
async def cb_tts_voice_del_exec(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    state: FSMContext | None = None,
    tts_repository: TTSRepository = default_tts_repo,
) -> None:
    await clear_tts_state_safe(state)
    locale = resolve_admin_locale(callback)
    vid = _parse_cb_entity_id(callback.data)
    if vid is None:
        await callback.answer(t("admin_tts.err.param", locale), show_alert=True)
        return
    async with session_factory.begin() as session:
        voice = await tts_repository.get_voice(session, vid)
        pid = voice.provider_id if voice else None
        await tts_repository.delete_voice(session, vid)
    done_prefix = t("admin_tts.del_voice.done_prefix", locale)
    if pid is not None:
        async with session_factory() as session:
            prov = await tts_repository.get_provider(session, pid)
            panel = (
                (
                    _render_tts_provider_text(prov, locale=locale),
                    _build_tts_provider_keyboard(prov, locale=locale),
                )
                if prov
                else None
            )
        if panel:
            await _edit_panel(callback, f"{done_prefix}\n\n{panel[0]}", panel[1], is_html=True)
            await callback.answer(t("admin_tts.toast.deleted", locale))
            return
    async with session_factory() as session:
        global_cfg = await tts_repository.get_chat_config(session, GLOBAL_TTS_CHAT_ID)
        providers = await tts_repository.list_providers(session)
        text = f"{done_prefix}\n\n{_render_ttshub_text(global_cfg, providers, locale=locale)}"
        kb = _build_ttshub_keyboard(global_cfg, providers, locale=locale)
    await _edit_panel(callback, text, kb, is_html=True)
    await callback.answer(t("admin_tts.toast.deleted", locale))
