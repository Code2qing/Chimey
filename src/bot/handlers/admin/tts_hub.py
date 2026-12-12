"""超管私聊控制台：🔊 全局 TTS 总览、全局配置与 TTS 供应商 CRUD 回调处理器。"""

import html

from aiogram import F
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

from src.bot.filters.admin import SuperAdminFilter
from src.bot.handlers.admin import admin_router
from src.bot.states import AdminTTSInputState
from src.db.repositories.tts import GLOBAL_TTS_CHAT_ID, TTSRepository
from src.db.repositories.tts import tts_repo as default_tts_repo
from src.db.session import SessionFactory

from .tts_keyboards import (
    _build_tts_provider_keyboard,
    _build_tts_voice_picker_keyboard,
    _build_ttshub_keyboard,
    _render_tts_provider_text,
    _render_ttshub_text,
)
from .tts_voices import (  # noqa: F401  向后兼容重导出
    cb_tts_voice_add_start,
    cb_tts_voice_cycle_format,
    cb_tts_voice_del_confirm,
    cb_tts_voice_del_exec,
    cb_tts_voice_detail,
    cb_tts_voice_edit_start,
    cb_tts_voice_preview,
    cb_tts_voice_toggle_syntax,
    clear_tts_state_safe,
    send_tts_voice_preview,
)
from .utils import _build_confirm_keyboard, _edit_panel, _parse_cb_entity_id, _parse_cb_int

_PROVIDER_EDIT_PROMPTS: dict[str, tuple[str, str]] = {
    "name": ("修改 TTS 供应商名称", "请输入新的供应商名称（不超过 64 字符）："),
    "base": (
        "修改 API Base",
        "请输入新的 API Base（Fish Audio 兼容地址：<code>https://api.fish.audio/compat/v1</code>）：",
    ),
    "key": ("更换 API Key", "请输入新的 API Key（发送后原消息将自动删除）："),
    "headers": (
        "配置扩展请求头 (JSON)",
        '请输入 JSON 对象（例如 <code>{"X-Fish-Latency": "normal"}</code>），发送 <code>-</code> 清空：',
    ),
}


async def _load_ttshub_panel(
    session_factory: SessionFactory,
    repo: TTSRepository,
    *,
    tts_timeout: float | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    """短只读事务读取全局 TTS 配置与供应商列表并构建面板文本与键盘。"""
    async with session_factory() as session:
        global_cfg = await repo.get_chat_config(session, GLOBAL_TTS_CHAT_ID)
        providers = await repo.list_providers(session)
        text = _render_ttshub_text(global_cfg, providers, tts_timeout=tts_timeout)
        kb = _build_ttshub_keyboard(global_cfg, providers, tts_timeout=tts_timeout)
    return text, kb


async def _refresh_ttshub(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    repo: TTSRepository,
    prefix: str = "",
    *,
    tts_timeout: float | None = None,
) -> None:
    text, kb = await _load_ttshub_panel(session_factory, repo, tts_timeout=tts_timeout)
    if prefix:
        text = f"{prefix}\n\n{text}"
    await _edit_panel(callback, text, kb, is_html=True)


@admin_router.callback_query(F.data == "adm:ttshub", SuperAdminFilter())
async def cb_tts_hub(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    tts_repository: TTSRepository = default_tts_repo,
) -> None:
    await state.clear()
    await _refresh_ttshub(callback, session_factory, tts_repository)
    await callback.answer()


@admin_router.callback_query(F.data == "adm:ttstoggle_global", SuperAdminFilter())
async def cb_tts_toggle_global(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    state: FSMContext | None = None,
    tts_repository: TTSRepository = default_tts_repo,
) -> None:
    await clear_tts_state_safe(state)
    async with session_factory.begin() as session:
        cfg = await tts_repository.get_chat_config(session, GLOBAL_TTS_CHAT_ID)
        new_state = not bool(cfg and cfg.enabled)
        await tts_repository.upsert_chat_config(session, GLOBAL_TTS_CHAT_ID, enabled=new_state)
    await _refresh_ttshub(callback, session_factory, tts_repository)
    await callback.answer(f"全局 TTS 总开关已{'开启' if new_state else '关闭'}")


@admin_router.callback_query(
    (F.data == "adm:ttsglobal_voice") | F.data.startswith("adm:ttsglobal_voice:"),
    SuperAdminFilter(),
)
async def cb_tts_global_voice_picker(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    state: FSMContext | None = None,
    tts_repository: TTSRepository = default_tts_repo,
) -> None:
    await clear_tts_state_safe(state)
    page = max(0, _parse_cb_int(callback.data, 2) or 0)
    async with session_factory() as session:
        global_cfg = await tts_repository.get_chat_config(session, GLOBAL_TTS_CHAT_ID)
        voices = await tts_repository.list_voices(session)
    cur_vid = global_cfg.voice_id if global_cfg else None
    kb = _build_tts_voice_picker_keyboard(
        voices,
        select_prefix="adm:ttsglobal_setv",
        current_voice_id=cur_vid,
        clear_callback="adm:ttsglobal_clearv",
        back_callback="adm:ttshub",
        clear_label="🗑️ 清除全局默认音色",
        page=page,
        page_prefix="adm:ttsglobal_voice",
    )
    await _edit_panel(callback, "🎙️ <b>选择全局默认 TTS 音色</b>：", kb, is_html=True)
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:ttsglobal_setv:"), SuperAdminFilter())
async def cb_tts_global_set_voice(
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
    found = False
    async with session_factory.begin() as session:
        if await tts_repository.get_voice(session, vid) is not None:
            await tts_repository.upsert_chat_config(session, GLOBAL_TTS_CHAT_ID, voice_id=vid)
            found = True
    if not found:
        await callback.answer("音色不存在", show_alert=True)
        return
    await _refresh_ttshub(callback, session_factory, tts_repository, prefix="✅ 已更新全局默认音色。")
    await callback.answer("已设为全局默认音色")


@admin_router.callback_query(F.data == "adm:ttsglobal_clearv", SuperAdminFilter())
async def cb_tts_global_clear_voice(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    state: FSMContext | None = None,
    tts_repository: TTSRepository = default_tts_repo,
) -> None:
    await clear_tts_state_safe(state)
    async with session_factory.begin() as session:
        await tts_repository.upsert_chat_config(session, GLOBAL_TTS_CHAT_ID, voice_id=None)
    await _refresh_ttshub(callback, session_factory, tts_repository)
    await callback.answer("已清除全局默认音色")


@admin_router.callback_query(F.data.startswith("adm:ttsglobal_cfg:"), SuperAdminFilter())
async def cb_tts_global_cfg_start(callback: CallbackQuery, state: FSMContext) -> None:
    field = (callback.data or "").split(":", 2)[-1]
    if field not in ("auto", "explicit"):
        await callback.answer("参数错误", show_alert=True)
        return
    await state.clear()
    await state.set_state(AdminTTSInputState.waiting_input)
    await state.update_data(tts_action=f"global_cfg_{field}")
    hint = (
        "请输入全局默认<b>短文本自动触发阈值</b>（整数，<code>0</code> 表示关闭自动触发，默认 <code>80</code>）："
        if field == "auto"
        else "请输入全局默认<b>主动请求语音最大字数上限</b>（正整数，默认 <code>300</code>）："
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🔙 取消返回", callback_data="adm:ttshub")]]
    )
    await _edit_panel(
        callback, f"📏 <b>修改全局语音阈值</b>\n\n{hint}\n\n发送 /cancel 可取消。", kb, is_html=True
    )
    await callback.answer()


@admin_router.callback_query(F.data == "adm:ttsprovadd", SuperAdminFilter())
async def cb_tts_provider_add_start(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await state.set_state(AdminTTSInputState.waiting_input)
    await state.update_data(tts_action="add_provider")
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🔙 返回", callback_data="adm:ttshub")]]
    )
    hint = (
        "🏢 <b>新增 TTS 供应商（OpenAI 兼容协议）</b>\n\n"
        "请按 <b>3 行</b> 发送供应商信息（含 Key，发送后本条消息将自动删除）：\n"
        "第 1 行：供应商名称（如 <code>Fish Audio</code>）\n"
        "第 2 行：API Base（如 <code>https://api.fish.audio/compat/v1</code>）\n"
        "第 3 行：API Key\n\n"
        "发送 /cancel 可取消。"
    )
    await _edit_panel(callback, hint, kb, is_html=True)
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:ttsprov:"), SuperAdminFilter())
async def cb_tts_provider_detail(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    tts_repository: TTSRepository = default_tts_repo,
) -> None:
    await state.clear()
    pid = _parse_cb_entity_id(callback.data)
    if pid is None:
        await callback.answer("参数错误", show_alert=True)
        return
    async with session_factory() as session:
        provider = await tts_repository.get_provider(session, pid)
        panel = (
            (_render_tts_provider_text(provider), _build_tts_provider_keyboard(provider))
            if provider
            else None
        )
    if not panel:
        await callback.answer("供应商不存在", show_alert=True)
        return
    await _edit_panel(callback, *panel, is_html=True)
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:ttsprovedit:"), SuperAdminFilter())
async def cb_tts_provider_edit_start(callback: CallbackQuery, state: FSMContext) -> None:
    parts = (callback.data or "").split(":", 3)
    pid = _parse_cb_entity_id(callback.data)
    if pid is None or len(parts) < 4 or parts[3] not in _PROVIDER_EDIT_PROMPTS:
        await callback.answer("参数错误", show_alert=True)
        return
    field = parts[3]
    label, hint = _PROVIDER_EDIT_PROMPTS[field]
    await state.clear()
    await state.set_state(AdminTTSInputState.waiting_input)
    await state.update_data(tts_action=f"edit_provider_{field}", entity_id=pid)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🔙 返回", callback_data=f"adm:ttsprov:{pid}")]]
    )
    await _edit_panel(
        callback, f"✏️ <b>{html.escape(label)}</b>\n\n{hint}\n\n发送 /cancel 可取消。", kb, is_html=True
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:ttsprovdel:"), SuperAdminFilter())
async def cb_tts_provider_del_confirm(
    callback: CallbackQuery, state: FSMContext | None = None
) -> None:
    await clear_tts_state_safe(state)
    pid = _parse_cb_entity_id(callback.data)
    if pid is None:
        await callback.answer("参数错误", show_alert=True)
        return
    kb = _build_confirm_keyboard("⚠️ 确认删除", f"adm:ttsprovdelok:{pid}", f"adm:ttsprov:{pid}")
    await _edit_panel(
        callback,
        "🗑️ <b>确认删除 TTS 供应商？</b>\n\n该供应商下的所有音色将被级联删除，已绑定群组和人设将自动解除引用。",
        kb,
        is_html=True,
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:ttsprovdelok:"), SuperAdminFilter())
async def cb_tts_provider_del_exec(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    state: FSMContext | None = None,
    tts_repository: TTSRepository = default_tts_repo,
) -> None:
    await clear_tts_state_safe(state)
    pid = _parse_cb_entity_id(callback.data)
    if pid is None:
        await callback.answer("参数错误", show_alert=True)
        return
    async with session_factory.begin() as session:
        await tts_repository.delete_provider(session, pid)
    await _refresh_ttshub(callback, session_factory, tts_repository, prefix="✅ TTS 供应商已删除。")
    await callback.answer("已删除")
