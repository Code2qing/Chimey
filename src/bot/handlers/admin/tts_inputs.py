"""超管私聊控制台：🔊 TTS 供应商、音色与双阈值配置的 FSM 文本输入处理器。"""

import html

from aiogram import F
from aiogram.fsm.context import FSMContext
from aiogram.types import Message
from sqlalchemy.exc import IntegrityError

from src.bot.filters.admin import SuperAdminFilter
from src.bot.handlers.admin import admin_router
from src.bot.states import AdminTTSInputState
from src.bot.utils.sender import safe_send_message
from src.db.repositories import ChatRepository
from src.db.repositories import chat_repo as default_chat_repo
from src.db.repositories.tts import GLOBAL_TTS_CHAT_ID, TTSRepository
from src.db.repositories.tts import tts_repo as default_tts_repo
from src.db.session import SessionFactory
from src.i18n import resolve_admin_locale, t
from src.services.llm_config import LLMConfigValidationError, encrypt_api_key
from src.services.tts import (
    TTSValidationError,
    parse_extra_headers_json,
    validate_api_base,
    validate_optional_voice_id,
    validate_price_per_m_bytes,
    validate_provider_name,
    validate_tts_provider_fields,
    validate_voice_speed,
    validate_voice_text_field,
)

from .tts_keyboards import (
    _build_chat_tts_keyboard,
    _build_tts_provider_keyboard,
    _build_tts_voice_keyboard,
    _build_ttshub_keyboard,
    _render_chat_tts_text,
    _render_tts_provider_text,
    _render_tts_voice_text,
    _render_ttshub_text,
)
from .utils import _send_panel_message


async def _delete_secret_safe(message: Message) -> None:
    try:
        await message.delete()
    except Exception:
        pass


async def _reply_error(message: Message, text: str, *, locale: str | None = None) -> None:
    await safe_send_message(
        message.bot,
        message.chat.id,
        t("admin_tts.input.retry_or_cancel", locale, error=text),
        parse_mode=None,
    )


async def _send_html_panel(message: Message, text: str, kb) -> None:
    await _send_panel_message(message.bot, message.chat.id, text, reply_markup=kb, is_html=True)


async def _handle_add_provider_preset(
    message: Message,
    state: FSMContext,
    sf: SessionFactory,
    repo: TTSRepository,
    data: dict,
    *,
    locale: str | None = None,
) -> None:
    await _delete_secret_safe(message)
    lines = [ln.strip() for ln in (message.text or "").strip().splitlines() if ln.strip()]
    if not lines:
        await _reply_error(message, t("admin_tts.input.err_need_key", locale), locale=locale)
        return
    if len(lines) == 1:
        name = str(data.get("preset_name") or "").strip()
        api_key = lines[0]
    else:
        name, api_key = lines[0], lines[1]
    api_base = str(data.get("preset_api_base") or "").strip()
    protocol = str(data.get("preset_protocol") or "openai_compat").strip()
    extra_headers = data.get("preset_extra_headers") or {}
    try:
        validate_tts_provider_fields(name, api_base, api_key, locale=locale)
        key_enc = encrypt_api_key(api_key)
    except (TTSValidationError, LLMConfigValidationError) as exc:
        await _reply_error(message, str(exc), locale=locale)
        return
    try:
        async with sf.begin() as session:
            prov = await repo.create_provider(
                session, name, api_base, key_enc, protocol=protocol, extra_headers=extra_headers
            )
    except IntegrityError:
        await _reply_error(
            message, t("admin_tts.input.err_prov_exists", locale, name=name), locale=locale
        )
        return
    await state.clear()
    async with sf() as session:
        fresh = await repo.get_provider(session, prov.id)
        if fresh is not None:
            header = t("admin_tts.input.created_preset", locale, name=html.escape(fresh.name))
            await _send_html_panel(
                message,
                f"{header}\n\n{_render_tts_provider_text(fresh, locale=locale)}",
                _build_tts_provider_keyboard(fresh, locale=locale),
            )


async def _handle_add_provider(
    message: Message,
    state: FSMContext,
    sf: SessionFactory,
    repo: TTSRepository,
    *,
    locale: str | None = None,
) -> None:
    await _delete_secret_safe(message)
    lines = [ln.strip() for ln in (message.text or "").strip().splitlines() if ln.strip()]
    if len(lines) < 3:
        await _reply_error(message, t("admin_tts.input.err_prov_3lines", locale), locale=locale)
        return
    name, api_base, api_key = lines[0], lines[1], lines[2]
    try:
        validate_tts_provider_fields(name, api_base, api_key, locale=locale)
        key_enc = encrypt_api_key(api_key)
    except (TTSValidationError, LLMConfigValidationError) as exc:
        await _reply_error(message, str(exc), locale=locale)
        return
    try:
        async with sf.begin() as session:
            prov = await repo.create_provider(session, name, api_base, key_enc)
    except IntegrityError:
        await _reply_error(
            message, t("admin_tts.input.err_prov_exists", locale, name=name), locale=locale
        )
        return
    await state.clear()
    async with sf() as session:
        fresh = await repo.get_provider(session, prov.id)
        if fresh is not None:
            header = t("admin_tts.input.created_custom", locale, name=html.escape(fresh.name))
            await _send_html_panel(
                message,
                f"{header}\n\n{_render_tts_provider_text(fresh, locale=locale)}",
                _build_tts_provider_keyboard(fresh, locale=locale),
            )


def _parse_provider_update(field: str, raw: str, *, locale: str | None = None) -> dict:
    if field == "name":
        return {"name": validate_provider_name(raw, locale=locale)}
    if field == "base":
        return {"api_base": validate_api_base(raw, locale=locale)}
    if field == "key":
        if not raw:
            raise TTSValidationError(t("admin_tts.val.api_key_empty", locale))
        return {"api_key_enc": encrypt_api_key(raw)}
    if field == "headers":
        return {"extra_headers": parse_extra_headers_json(raw, locale=locale)}
    return {}


async def _handle_edit_provider(
    message: Message,
    state: FSMContext,
    sf: SessionFactory,
    repo: TTSRepository,
    field: str,
    pid: int,
    *,
    locale: str | None = None,
) -> None:
    if field == "key":
        await _delete_secret_safe(message)
    raw = (message.text or "").strip()
    try:
        updates = _parse_provider_update(field, raw, locale=locale)
    except (TTSValidationError, LLMConfigValidationError) as exc:
        await _reply_error(message, str(exc), locale=locale)
        return
    try:
        async with sf.begin() as session:
            updated = await repo.update_provider(session, pid, **updates)
    except IntegrityError:
        await _reply_error(
            message, t("admin_tts.input.err_prov_name_exists", locale), locale=locale
        )
        return
    await state.clear()
    if updated is None:
        await safe_send_message(
            message.bot, message.chat.id, t("admin_tts.input.err_prov_missing", locale), parse_mode=None
        )
        return
    async with sf() as session:
        fresh = await repo.get_provider(session, pid)
        if fresh is not None:
            header = t("admin_tts.input.updated_prov", locale)
            await _send_html_panel(
                message,
                f"{header}\n\n{_render_tts_provider_text(fresh, locale=locale)}",
                _build_tts_provider_keyboard(fresh, locale=locale),
            )


async def _handle_add_voice(
    message: Message,
    state: FSMContext,
    sf: SessionFactory,
    repo: TTSRepository,
    pid: int,
    *,
    locale: str | None = None,
) -> None:
    lines = [ln.strip() for ln in (message.text or "").strip().splitlines() if ln.strip()]
    if len(lines) < 2:
        await _reply_error(message, t("admin_tts.input.err_voice_2lines", locale), locale=locale)
        return
    try:
        display_name = validate_voice_text_field(
            lines[0], t("admin_tts.input.field_voice_name", locale), locale=locale
        )
        model_key = validate_voice_text_field(
            lines[1], t("admin_tts.input.field_model_key", locale), locale=locale
        )
        voice_id = validate_optional_voice_id(lines[2], locale=locale) if len(lines) >= 3 else ""
    except TTSValidationError as exc:
        await _reply_error(message, str(exc), locale=locale)
        return
    try:
        async with sf.begin() as session:
            voice = await repo.create_voice(
                session,
                provider_id=pid,
                display_name=display_name,
                model_key=model_key,
                voice_id=voice_id,
            )
    except IntegrityError:
        await state.clear()
        await safe_send_message(
            message.bot,
            message.chat.id,
            t("admin_tts.input.err_parent_missing", locale),
            parse_mode=None,
        )
        return
    await state.clear()
    async with sf() as session:
        fresh = await repo.get_voice(session, voice.id)
        global_cfg = await repo.get_chat_config(session, GLOBAL_TTS_CHAT_ID)
        if fresh is not None:
            is_default = bool(global_cfg and global_cfg.voice_id == fresh.id)
            header = t("admin_tts.input.created_voice", locale, name=html.escape(fresh.display_name))
            await _send_html_panel(
                message,
                f"{header}\n\n{_render_tts_voice_text(fresh, is_default, locale=locale)}",
                _build_tts_voice_keyboard(fresh, is_default, locale=locale),
            )


def _parse_voice_update(field: str, raw: str, *, locale: str | None = None) -> dict:
    if field == "name":
        return {
            "display_name": validate_voice_text_field(
                raw, t("admin_tts.input.field_voice_name", locale), locale=locale
            )
        }
    if field == "model":
        return {
            "model_key": validate_voice_text_field(
                raw, t("admin_tts.input.field_model_key", locale), locale=locale
            )
        }
    if field == "voice_id":
        return {"voice_id": validate_optional_voice_id(raw, locale=locale)}
    if field == "speed":
        return {"speed": validate_voice_speed(raw, locale=locale)}
    if field == "price":
        return {"price_per_m_bytes": validate_price_per_m_bytes(raw, locale=locale)}
    return {}


async def _handle_edit_voice(
    message: Message,
    state: FSMContext,
    sf: SessionFactory,
    repo: TTSRepository,
    field: str,
    vid: int,
    *,
    locale: str | None = None,
) -> None:
    raw = (message.text or "").strip()
    try:
        updates = _parse_voice_update(field, raw, locale=locale)
    except TTSValidationError as exc:
        await _reply_error(message, str(exc), locale=locale)
        return
    async with sf.begin() as session:
        updated = await repo.update_voice(session, vid, **updates)
    await state.clear()
    if updated is None:
        await safe_send_message(
            message.bot, message.chat.id, t("admin_tts.input.err_voice_missing", locale), parse_mode=None
        )
        return
    async with sf() as session:
        fresh = await repo.get_voice(session, vid)
        global_cfg = await repo.get_chat_config(session, GLOBAL_TTS_CHAT_ID)
        if fresh is not None:
            is_default = bool(global_cfg and global_cfg.voice_id == fresh.id)
            header = t("admin_tts.input.updated_voice", locale)
            await _send_html_panel(
                message,
                f"{header}\n\n{_render_tts_voice_text(fresh, is_default, locale=locale)}",
                _build_tts_voice_keyboard(fresh, is_default, locale=locale),
            )


def _parse_threshold_input(
    raw: str, field: str, allow_inherit: bool, *, locale: str | None = None
) -> int | None:
    clean = raw.strip()
    if allow_inherit and clean.lower() in ("-", "无", "继承", "inherit", "none"):
        return None
    try:
        val = int(clean)
    except ValueError as exc:
        raise TTSValidationError(t("admin_tts.val.int_invalid", locale)) from exc
    min_val = 0 if field == "auto" else 1
    if val < min_val or val > 5000:
        raise TTSValidationError(t("admin_tts.val.int_range", locale, min=min_val))
    return val


async def _handle_threshold_input(
    message: Message,
    state: FSMContext,
    sf: SessionFactory,
    t_repo: TTSRepository,
    c_repo: ChatRepository,
    field: str,
    chat_id: int,
    *,
    locale: str | None = None,
) -> None:
    is_global = chat_id == GLOBAL_TTS_CHAT_ID
    try:
        parsed = _parse_threshold_input(
            message.text or "", field, allow_inherit=not is_global, locale=locale
        )
    except TTSValidationError as exc:
        await _reply_error(message, str(exc), locale=locale)
        return
    db_field = "auto_max_chars" if field == "auto" else "explicit_max_chars"
    async with sf.begin() as session:
        await t_repo.upsert_chat_config(session, chat_id, **{db_field: parsed})
    await state.clear()
    async with sf() as session:
        if is_global:
            global_cfg = await t_repo.get_chat_config(session, GLOBAL_TTS_CHAT_ID)
            providers = await t_repo.list_providers(session)
            header = t("admin_tts.input.updated_global_thresh", locale)
            await _send_html_panel(
                message,
                f"{header}\n\n{_render_ttshub_text(global_cfg, providers, locale=locale)}",
                _build_ttshub_keyboard(global_cfg, providers, locale=locale),
            )
            return
        chat = await c_repo.get_chat(session, chat_id)
        global_cfg, chat_cfg = await t_repo.get_effective_configs(session, chat_id)
        if chat is not None:
            header = t("admin_tts.input.updated_chat_thresh", locale)
            await _send_html_panel(
                message,
                f"{header}\n\n{_render_chat_tts_text(chat, global_cfg, chat_cfg, locale=locale)}",
                _build_chat_tts_keyboard(chat, global_cfg, chat_cfg, locale=locale),
            )


@admin_router.message(
    AdminTTSInputState.waiting_input,
    SuperAdminFilter(),
    F.chat.type == "private",
    F.text,
)
async def handle_tts_text_input(
    message: Message,
    state: FSMContext,
    session_factory: SessionFactory,
    tts_repository: TTSRepository = default_tts_repo,
    chat_repo: ChatRepository = default_chat_repo,
) -> None:
    """统一分发超管面板的 TTS FSM 文本输入。"""
    locale = resolve_admin_locale(message)
    data = await state.get_data()
    action = str(data.get("tts_action") or "")
    entity_id = data.get("entity_id")
    chat_id = data.get("chat_id")

    if action == "add_provider_preset":
        await _handle_add_provider_preset(
            message, state, session_factory, tts_repository, data, locale=locale
        )
        return
    if action == "add_provider":
        await _handle_add_provider(message, state, session_factory, tts_repository, locale=locale)
        return
    if action.startswith("edit_provider_") and isinstance(entity_id, int):
        field = action.removeprefix("edit_provider_")
        await _handle_edit_provider(
            message, state, session_factory, tts_repository, field, entity_id, locale=locale
        )
        return
    if action == "add_voice" and isinstance(entity_id, int):
        await _handle_add_voice(
            message, state, session_factory, tts_repository, entity_id, locale=locale
        )
        return
    if action.startswith("edit_voice_") and isinstance(entity_id, int):
        field = action.removeprefix("edit_voice_")
        await _handle_edit_voice(
            message, state, session_factory, tts_repository, field, entity_id, locale=locale
        )
        return
    if action in ("global_cfg_auto", "global_cfg_explicit"):
        field = action.removeprefix("global_cfg_")
        await _handle_threshold_input(
            message,
            state,
            session_factory,
            tts_repository,
            chat_repo,
            field,
            GLOBAL_TTS_CHAT_ID,
            locale=locale,
        )
        return
    if action in ("chat_cfg_auto", "chat_cfg_explicit") and isinstance(chat_id, int):
        field = action.removeprefix("chat_cfg_")
        await _handle_threshold_input(
            message,
            state,
            session_factory,
            tts_repository,
            chat_repo,
            field,
            chat_id,
            locale=locale,
        )
        return

    await state.clear()
    await safe_send_message(
        message.bot, message.chat.id, t("admin_tts.input.err_state_expired", locale), parse_mode=None
    )
