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
)
from .utils import _build_confirm_keyboard, _edit_panel, _parse_cb_entity_id

logger = logging.getLogger("memoflow.admin.tts")

_TTS_SYNTAX_ORDER = tuple(EMOTION_SYNTAX_LABELS.keys())

_VOICE_EDIT_PROMPTS: dict[str, tuple[str, str]] = {
    "name": ("修改音色名称", "请输入新的音色显示名称（如 <code>温柔御姐</code>）："),
    "model": (
        "修改模型标识 (model_key)",
        "请输入模型标识（如 <code>fish-audio/s3-pro</code> 或 <code>fish-audio/s3-pro-free</code>）：",
    ),
    "voice_id": (
        "修改 Voice ID",
        "请输入目标音色 ID（如 Fish Audio 音色 ID），发送 <code>-</code> 表示使用模型默认音色：",
    ),
    "speed": ("修改默认语速", "请输入语速倍率（<code>0.5</code> ~ <code>2.0</code>，默认 <code>1.0</code>）："),
    "price": (
        "修改计费单价",
        "请输入每百万 UTF-8 字节消耗的 Credits（非负数字，免费档填 <code>0</code>）：",
    ),
}


async def clear_tts_state_safe(state: FSMContext | None) -> None:
    if state is not None:
        await state.clear()


async def send_tts_voice_preview(
    callback: CallbackQuery, voice: Any, title_prefix: str = "试听成功"
) -> None:
    """复用的试听合成与语音发送逻辑（捕获 TTS 与 Telegram 异常并反馈给管理员）。"""
    if callback.message is None:
        return
    try:
        audio = await tts_service.synthesize_preview(voice)
        voice_file = BufferedInputFile(audio.audio_bytes, filename=f"preview.{audio.file_ext}")
        caption = (
            f"🔊 <b>{html.escape(title_prefix)}</b>：{html.escape(voice.display_name)} "
            f"(<code>{html.escape(voice.model_key)}</code>, {audio.elapsed_seconds:.2f}s)"
        )
        await callback.bot.send_voice(
            chat_id=callback.message.chat.id, voice=voice_file, caption=caption, parse_mode="HTML"
        )
    except (TTSError, TelegramBadRequest) as exc:
        await callback.bot.send_message(
            chat_id=callback.message.chat.id, text=f"❌ 试听失败：{exc}"
        )
    except Exception as exc:
        logger.warning("TTS 试听异常 (voice_id=%s): %s", getattr(voice, "id", None), exc)
        await callback.bot.send_message(
            chat_id=callback.message.chat.id, text=f"❌ 试听出现异常：{exc}"
        )


async def _refresh_voice_detail(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    repo: TTSRepository,
    voice_id: int,
) -> bool:
    async with session_factory() as session:
        voice = await repo.get_voice(session, voice_id)
        global_cfg = await repo.get_chat_config(session, GLOBAL_TTS_CHAT_ID)
        if voice is None:
            return False
        is_default = bool(global_cfg and global_cfg.voice_id == voice.id)
        text = _render_tts_voice_text(voice, is_default)
        kb = _build_tts_voice_keyboard(voice, is_default)
    await _edit_panel(callback, text, kb, is_html=True)
    return True


@admin_router.callback_query(F.data.startswith("adm:ttsvoiceadd:"), SuperAdminFilter())
async def cb_tts_voice_add_start(callback: CallbackQuery, state: FSMContext) -> None:
    pid = _parse_cb_entity_id(callback.data)
    if pid is None:
        await callback.answer("参数错误", show_alert=True)
        return
    await state.clear()
    await state.set_state(AdminTTSInputState.waiting_input)
    await state.update_data(tts_action="add_voice", entity_id=pid)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🔙 返回", callback_data=f"adm:ttsprov:{pid}")]]
    )
    hint = (
        "➕ <b>新增 TTS 音色</b>\n\n"
        "请按 <b>2~3 行</b> 发送音色信息：\n"
        "第 1 行：音色名称（如 <code>温柔女声 S3</code>）\n"
        "第 2 行：模型标识（如 <code>fish-audio/s3-pro</code> 或 <code>fish-audio/s3-pro-free</code>）\n"
        "第 3 行（可选）：Voice ID（如 Fish 音色 ID，留空则使用模型默认音色）\n\n"
        "发送 /cancel 可取消。"
    )
    await _edit_panel(callback, hint, kb, is_html=True)
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:ttsvoice:"), SuperAdminFilter())
async def cb_tts_voice_detail(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    tts_repository: TTSRepository = default_tts_repo,
) -> None:
    await state.clear()
    vid = _parse_cb_entity_id(callback.data)
    if vid is None:
        await callback.answer("参数错误", show_alert=True)
        return
    ok = await _refresh_voice_detail(callback, session_factory, tts_repository, vid)
    await callback.answer("" if ok else "音色不存在", show_alert=not ok)


@admin_router.callback_query(F.data.startswith("adm:ttsvoiceedit:"), SuperAdminFilter())
async def cb_tts_voice_edit_start(callback: CallbackQuery, state: FSMContext) -> None:
    parts = (callback.data or "").split(":", 3)
    vid = _parse_cb_entity_id(callback.data)
    if vid is None or len(parts) < 4 or parts[3] not in _VOICE_EDIT_PROMPTS:
        await callback.answer("参数错误", show_alert=True)
        return
    field = parts[3]
    label, hint = _VOICE_EDIT_PROMPTS[field]
    await state.clear()
    await state.set_state(AdminTTSInputState.waiting_input)
    await state.update_data(tts_action=f"edit_voice_{field}", entity_id=vid)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🔙 返回", callback_data=f"adm:ttsvoice:{vid}")]]
    )
    await _edit_panel(
        callback, f"✏️ <b>{html.escape(label)}</b>\n\n{hint}\n\n发送 /cancel 可取消。", kb, is_html=True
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
    vid = _parse_cb_entity_id(callback.data)
    if vid is None:
        await callback.answer("参数错误", show_alert=True)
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
        await callback.answer("音色不存在", show_alert=True)
        return
    await _refresh_voice_detail(callback, session_factory, tts_repository, vid)
    await callback.answer(f"情绪控制已切换为：{EMOTION_SYNTAX_LABELS[next_syntax]}")


@admin_router.callback_query(F.data.startswith("adm:ttsvoicefmt:"), SuperAdminFilter())
async def cb_tts_voice_cycle_format(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    state: FSMContext | None = None,
    tts_repository: TTSRepository = default_tts_repo,
) -> None:
    await clear_tts_state_safe(state)
    vid = _parse_cb_entity_id(callback.data)
    if vid is None:
        await callback.answer("参数错误", show_alert=True)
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
        await callback.answer("音色不存在", show_alert=True)
        return
    await _refresh_voice_detail(callback, session_factory, tts_repository, vid)
    await callback.answer(f"音频格式已切换为：{next_fmt}")


@admin_router.callback_query(F.data.startswith("adm:ttsvoicetest:"), SuperAdminFilter())
async def cb_tts_voice_preview(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    state: FSMContext | None = None,
    tts_repository: TTSRepository = default_tts_repo,
) -> None:
    await clear_tts_state_safe(state)
    vid = _parse_cb_entity_id(callback.data)
    if vid is None or callback.message is None:
        await callback.answer("参数错误", show_alert=True)
        return
    async with session_factory() as session:
        voice = await tts_repository.get_voice(session, vid)
    if voice is None:
        await callback.answer("音色不存在", show_alert=True)
        return
    await callback.answer("🔊 正在合成试听语音…")
    await send_tts_voice_preview(callback, voice, title_prefix="试听成功")


@admin_router.callback_query(F.data.startswith("adm:ttsvoicedel:"), SuperAdminFilter())
async def cb_tts_voice_del_confirm(
    callback: CallbackQuery, state: FSMContext | None = None
) -> None:
    await clear_tts_state_safe(state)
    vid = _parse_cb_entity_id(callback.data)
    if vid is None:
        await callback.answer("参数错误", show_alert=True)
        return
    kb = _build_confirm_keyboard("⚠️ 确认删除", f"adm:ttsvoicedelok:{vid}", f"adm:ttsvoice:{vid}")
    await _edit_panel(
        callback,
        "🗑️ <b>确认删除该音色？</b>\n\n已绑定该音色的全局默认、人设与群组覆盖将自动解除。",
        kb,
        is_html=True,
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:ttsvoicedelok:"), SuperAdminFilter())
async def cb_tts_voice_del_exec(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    state: FSMContext | None = None,
    tts_repository: TTSRepository = default_tts_repo,
) -> None:
    await clear_tts_state_safe(state)
    vid = _parse_cb_entity_id(callback.data)
    if vid is None:
        await callback.answer("参数错误", show_alert=True)
        return
    async with session_factory.begin() as session:
        voice = await tts_repository.get_voice(session, vid)
        pid = voice.provider_id if voice else None
        await tts_repository.delete_voice(session, vid)
    if pid is not None:
        async with session_factory() as session:
            prov = await tts_repository.get_provider(session, pid)
            panel = (
                (_render_tts_provider_text(prov), _build_tts_provider_keyboard(prov))
                if prov
                else None
            )
        if panel:
            await _edit_panel(callback, f"✅ 音色已删除。\n\n{panel[0]}", panel[1], is_html=True)
            await callback.answer("已删除")
            return
    async with session_factory() as session:
        global_cfg = await tts_repository.get_chat_config(session, GLOBAL_TTS_CHAT_ID)
        providers = await tts_repository.list_providers(session)
        text = f"✅ 音色已删除。\n\n{_render_ttshub_text(global_cfg, providers)}"
        kb = _build_ttshub_keyboard(global_cfg, providers)
    await _edit_panel(callback, text, kb, is_html=True)
    await callback.answer("已删除")
