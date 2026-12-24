"""代理对话：FSM 代理问答会话与私聊兜底。"""

import asyncio
import html
import logging
from dataclasses import dataclass
from typing import Any

from aiogram import F
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from src.bot.filters.admin import SuperAdminFilter
from src.bot.handlers.admin import admin_router
from src.bot.states import AdminProxyChatState
from src.bot.utils.media import extract_and_download_photo, extract_target_photo
from src.bot.utils.sender import (
    resolve_telegram_message_links,
    safe_send_message,
)
from src.bot.utils.typing import (
    keep_typing_alive as _keep_typing_alive,
)
from src.bot.utils.typing import (
    stop_typing_task as _stop_typing_task,
)
from src.bot.utils.voice_delivery import (
    append_tts_notice,
    deliver_voice_or_text,
    prepare_and_synthesize_tts,
)
from src.db.repositories import ChatRepository, LLMRepository
from src.db.repositories import chat_repo as default_chat_repo
from src.db.repositories import llm_repo as default_llm_repo
from src.db.session import SessionFactory
from src.i18n import resolve_admin_locale, resolve_chat_locale, resolve_user_locale, t
from src.services.agent import agent_service
from src.services.agent_types import extract_partial_usage_records
from src.services.billing import LLMCallUsage
from src.services.global_config_schema import normalize_chat_max_iterations
from src.services.llm import LLMAuthError
from src.services.llm_config import (
    LLMConfigError,
    LLMNotConfiguredError,
    ResolvedLLMConfig,
    resolve_chat_llm_config,
)
from src.services.memory import memory_service
from src.services.persona import format_persona_summary_label, resolve_effective_system_prompt
from src.services.tts.config import resolve_chat_tts_config
from src.services.tts.types import ResolvedTTSConfig

from .keyboards import _build_proxy_chat_keyboard
from .utils import _edit_panel

logger = logging.getLogger("chimey.admin.proxy")


async def _safe_log_proxy_usage(
    session_factory: SessionFactory,
    target_chat_id: int,
    user_id: int | None,
    message_id: int,
    records: list[LLMCallUsage],
    llm_repo: LLMRepository = default_llm_repo,
) -> None:
    """在独立写事务中记录超管代理对话积分流水。"""
    if not records:
        return
    try:
        async with session_factory.begin() as session:
            for rec in records:
                effective_scene = (
                    rec.scene
                    if rec.scene and rec.scene.startswith("admin_proxy")
                    else "admin_proxy"
                )
                await llm_repo.record_usage(
                    session=session,
                    chat_id=target_chat_id,
                    user_id=user_id,
                    message_id=message_id,
                    scene=effective_scene,
                    counts_toward_quota=False,
                    provider_name=rec.provider_name,
                    model_key=rec.model_key,
                    prompt_tokens=rec.prompt_tokens,
                    cached_tokens=rec.cached_tokens,
                    completion_tokens=rec.completion_tokens,
                    credits_cost=rec.credits_cost,
                )
    except Exception as exc:
        logger.warning("记录超管代理对话积分流水异常 (chat=%s): %s", target_chat_id, exc)


def _build_proxy_confirm_payload(
    chat_id: int,
    chat_title: str,
    timezone_str: str,
    persona_label: str,
    *,
    locale: str | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    """构造进入代理会话模式的确认文案（受控 HTML）与内联操作键盘。"""
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(text=t("adm.proxy.btn.exit", locale), callback_data="proxy_exit"),
            InlineKeyboardButton(text=t("adm.proxy.btn.switch", locale), callback_data="proxy_switch"),
        ]]
    )
    confirm_text = t(
        "adm.proxy.entered",
        locale,
        title=html.escape(chat_title),
        chat_id=chat_id,
        tz=html.escape(timezone_str),
        persona=html.escape(persona_label),
    )
    return confirm_text, kb


@admin_router.callback_query(F.data.startswith("proxy_chat:"), SuperAdminFilter())
async def cb_select_proxy_chat(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
) -> None:
    """响应内联按钮点击，进入指定群组的代理会话状态"""
    locale = resolve_admin_locale(callback)
    try:
        target_chat_id = int(callback.data.split(":")[1])
    except (ValueError, IndexError):
        await callback.answer(t("adm.err.invalid_param", locale), show_alert=True)
        return
    async with session_factory() as session:
        chat_rec = await chat_repo.get_chat(session, target_chat_id)
    if not chat_rec:
        await callback.answer(t("adm.proxy.err.chat_not_found", locale), show_alert=True)
        return
    chat_title = chat_rec.title or f"Chat {chat_rec.chat_id}"
    timezone_str = chat_rec.timezone or "Asia/Shanghai"
    effective_prompt = resolve_effective_system_prompt(chat_rec)
    persona_label = format_persona_summary_label(chat_rec, locale=locale)
    await state.clear()
    await state.set_state(AdminProxyChatState.chatting)
    await state.update_data(
        target_chat_id=chat_rec.chat_id,
        target_chat_title=chat_title,
        timezone=timezone_str,
        custom_prompt=effective_prompt,
    )
    confirm_text, kb = _build_proxy_confirm_payload(
        chat_rec.chat_id, chat_title, timezone_str, persona_label, locale=locale
    )
    await _edit_panel(callback, confirm_text, kb, is_html=True)
    await callback.answer(t("adm.proxy.toast.switched", locale, title=chat_title))


@admin_router.callback_query(F.data == "proxy_exit", SuperAdminFilter())
async def cb_exit_proxy_chat(callback: CallbackQuery, state: FSMContext) -> None:
    """通过按钮退出代理会话模式"""
    locale = resolve_admin_locale(callback)
    data = await state.get_data()
    title = str(data.get("target_chat_title") or t("entry.exit.default_group", locale))
    await state.clear()
    await _edit_panel(
        callback,
        t("adm.proxy.exited", locale, title=html.escape(title)),
        is_html=True,
    )
    await callback.answer(t("adm.proxy.toast.exited", locale))


@admin_router.callback_query(F.data == "proxy_switch", SuperAdminFilter())
async def cb_switch_proxy_chat(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
) -> None:
    """重新展示群组列表供管理员切换"""
    locale = resolve_admin_locale(callback)
    async with session_factory() as session:
        chats = await chat_repo.list_all_chats(session)
        kb = _build_proxy_chat_keyboard(chats, locale=locale) if chats else None
    if not kb:
        await callback.answer(t("adm.proxy.no_groups_short", locale), show_alert=True)
        return
    await _edit_panel(
        callback,
        t("adm.proxy.switch_prompt", locale),
        kb,
        is_html=True,
    )
    await callback.answer()


@admin_router.callback_query(F.data == "proxy_cancel", SuperAdminFilter())
async def cb_cancel_proxy_chat(callback: CallbackQuery) -> None:
    """取消群组选择"""
    locale = resolve_admin_locale(callback)
    await _edit_panel(callback, t("adm.proxy.cancelled", locale), is_html=True)
    await callback.answer()


@dataclass(slots=True)
class _ProxyContext:
    """代理对话短只读事务加载的标量上下文，避免持有 ORM 对象。"""

    llm_cfg: ResolvedLLMConfig | None
    recent_context: list[dict[str, str]]
    timezone_str: str
    title: str
    custom_prompt: str | None
    tts_cfg: ResolvedTTSConfig | None
    max_iterations: int | None
    chat_language: str | None
    err_text: str | None = None


async def _load_proxy_context(
    session_factory: SessionFactory,
    target_chat_id: int,
    fallback_timezone: str,
    fallback_title: str,
    fallback_prompt: str | None,
    chat_repo: ChatRepository = default_chat_repo,
    *,
    locale: str | None = None,
) -> _ProxyContext:
    """短只读事务：实时读取最新群配置（时区、标题、语言、生效人设、最大迭代轮数）、解析按群 LLM/TTS 配置并构建工作记忆。"""
    live_tz = fallback_timezone
    live_title = fallback_title
    live_prompt = fallback_prompt
    live_max_iter: int | None = None
    live_lang: str | None = None
    async with session_factory() as session:
        chat_rec = await chat_repo.get_chat(session, target_chat_id)
        if chat_rec is not None and isinstance(getattr(chat_rec, "chat_id", None), int):
            raw_tz = getattr(chat_rec, "timezone", None)
            if isinstance(raw_tz, str) and raw_tz.strip():
                live_tz = raw_tz
            raw_title = getattr(chat_rec, "title", None)
            if isinstance(raw_title, str) and raw_title.strip():
                live_title = raw_title
            live_prompt = resolve_effective_system_prompt(chat_rec)
            live_max_iter = normalize_chat_max_iterations(
                getattr(chat_rec, "agent_max_iterations", None)
            )
            raw_lang = getattr(chat_rec, "language", None)
            if isinstance(raw_lang, str) and raw_lang.strip():
                live_lang = raw_lang.strip()
        try:
            llm_cfg = await resolve_chat_llm_config(
                session, target_chat_id, chat_repo, locale=locale
            )
        except LLMNotConfiguredError:
            return _ProxyContext(
                None, [], live_tz, live_title, live_prompt, None, None, live_lang,
                f"⚠️ {t('chat.llm_not_configured', locale)}",
            )
        except LLMConfigError as exc:
            return _ProxyContext(
                None, [], live_tz, live_title, live_prompt, None, None, live_lang, f"⚠️ {exc}"
            )
        tts_cfg = await resolve_chat_tts_config(session, target_chat_id, chat_record=chat_rec)
        recent_context = await memory_service.build_working_memory(
            session=session, chat_id=target_chat_id, timezone_str=live_tz
        )
    return _ProxyContext(
        llm_cfg, recent_context, live_tz, live_title, live_prompt, tts_cfg, live_max_iter, live_lang
    )


async def _handle_proxy_turn_error(
    exc: Exception,
    session_factory: SessionFactory,
    target_chat_id: int,
    sender_id: int | None,
    message: Message,
    bot: Any,
    is_custom_llm: bool,
    llm_repo: LLMRepository = default_llm_repo,
    *,
    locale: str | None = None,
) -> None:
    """代理对话失败时落账部分消耗并在自定义 Key 失效时反馈管理员。"""
    await _safe_log_proxy_usage(
        session_factory,
        target_chat_id,
        sender_id,
        message.message_id,
        extract_partial_usage_records(exc),
        llm_repo=llm_repo,
    )
    if isinstance(exc, LLMAuthError) and is_custom_llm:
        await safe_send_message(
            bot,
            message.chat.id,
            t("adm.proxy.auth_error", locale),
            reply_to_message_id=message.message_id,
        )
        return
    raise exc


async def _send_proxy_success_reply(
    session_factory: SessionFactory,
    target_chat_id: int,
    sender_id: int | None,
    message: Message,
    bot: Any,
    reply_content: Any,
    llm_repo: LLMRepository,
    tts_cfg: ResolvedTTSConfig | None = None,
    *,
    locale: str | None = None,
) -> None:
    """记录成功调用流水，并按需合成语音后将回复消息发回管理员私聊。"""
    delivery = await prepare_and_synthesize_tts(
        bot=bot,
        action_chat_id=message.chat.id,
        raw_reply=str(reply_content),
        tts_config=tts_cfg,
        scene="admin_proxy_tts",
        source_chat_id=target_chat_id,
        locale=locale,
    )
    records = list(getattr(reply_content, "usage_records", None) or [])
    if delivery.usage is not None:
        records.append(delivery.usage)
    await _safe_log_proxy_usage(
        session_factory, target_chat_id, sender_id, message.message_id, records, llm_repo=llm_repo
    )
    resolved = resolve_telegram_message_links(text=delivery.clean_text, chat_id=target_chat_id)
    display = append_tts_notice(resolved, delivery.notice)
    await deliver_voice_or_text(
        bot=bot,
        chat_id=message.chat.id,
        display_text=display,
        delivery=delivery,
        reply_to_message_id=message.message_id,
        parse_mode="HTML",
        fallback_sender=safe_send_message,
    )


async def _execute_proxy_turn(
    message: Message,
    bot: Any,
    session_factory: SessionFactory,
    target_chat_id: int,
    proxy_ctx: _ProxyContext,
    user_query: str,
    image_data_url: str | None,
    llm_repo: LLMRepository = default_llm_repo,
    typing_task: asyncio.Task[Any] | None = None,
    *,
    locale: str | None = None,
) -> None:
    """在无长事务状态下执行代理 Agent 对话、记录流水并返回给管理员私聊。"""
    llm_cfg = proxy_ctx.llm_cfg
    assert llm_cfg is not None
    sender = message.from_user
    sender_name = (sender.full_name or sender.username or "Admin") if sender else "Admin"
    sender_id = sender.id if sender else None
    bot_info = await bot.me()
    try:
        chat_kwargs: dict[str, Any] = {
            "session_factory": session_factory,
            "chat_id": target_chat_id,
            "chat_title": proxy_ctx.title,
            "timezone_str": proxy_ctx.timezone_str,
            "user_query": user_query,
            "recent_context": proxy_ctx.recent_context,
            "llm_config": llm_cfg,
            "custom_system_prompt": proxy_ctx.custom_prompt,
            "sender_name": sender_name,
            "bot_name": bot_info.full_name or bot_info.username or "Chimey",
            "image_data_url": image_data_url,
            "chat_language": resolve_chat_locale(proxy_ctx.chat_language),
        }
        if proxy_ctx.tts_cfg is not None:
            chat_kwargs["tts_config"] = proxy_ctx.tts_cfg
        if proxy_ctx.max_iterations is not None:
            chat_kwargs["max_iterations"] = proxy_ctx.max_iterations
        reply_content = await agent_service.chat(**chat_kwargs)
    except Exception as exc:
        await _handle_proxy_turn_error(
            exc, session_factory, target_chat_id, sender_id,
            message, bot, llm_cfg.is_custom, llm_repo=llm_repo, locale=locale,
        )
        return
    if typing_task is not None:
        await _stop_typing_task(typing_task)
    await _send_proxy_success_reply(
        session_factory, target_chat_id, sender_id, message, bot,
        reply_content, llm_repo, tts_cfg=proxy_ctx.tts_cfg, locale=locale,
    )


async def _resolve_proxy_query(
    bot: Any, message: Message, *, locale: str | None = None
) -> tuple[str | None, str | None]:
    """提取代理私聊提问文本与图片 Data URL；图片下载失败时已提示并返回 (None, None)。"""
    image_data_url = await extract_and_download_photo(bot, message)
    if extract_target_photo(message) is not None and not image_data_url:
        await safe_send_message(
            bot,
            message.chat.id,
            t("chat.image_fetch_failed", locale),
            reply_to_message_id=message.message_id,
        )
        return None, None
    raw_text = (message.text or message.caption or "").strip()
    user_query = raw_text or (
        t("chat.default_photo_query", locale) if image_data_url else t("adm.proxy.default_hello", locale)
    )
    return user_query, image_data_url


@admin_router.message(
    AdminProxyChatState.chatting,
    SuperAdminFilter(),
    F.chat.type == "private",
    (F.text | F.photo),
    ~(F.text.startswith("/") | F.caption.startswith("/")),
)
async def handle_proxy_chat_message(
    message: Message,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    llm_repo: LLMRepository = default_llm_repo,
) -> None:
    """处于群组代理状态下，将管理员私聊发言代入目标群执行问答并将结果发回私聊"""
    bot = message.bot
    locale = resolve_admin_locale(message)
    data = await state.get_data()
    target_chat_id = data.get("target_chat_id")
    if not target_chat_id:
        await state.clear()
        await safe_send_message(
            bot,
            message.chat.id,
            t("adm.proxy.session_expired", locale),
            reply_to_message_id=message.message_id,
        )
        return
    user_query, image_data_url = await _resolve_proxy_query(bot, message, locale=locale)
    if user_query is None:
        return
    timezone_str = data.get("timezone", "Asia/Shanghai")
    fallback_title = data.get("target_chat_title") or t("entry.exit.default_group", locale)
    fallback_prompt = data.get("custom_prompt")
    proxy_ctx = await _load_proxy_context(
        session_factory,
        target_chat_id,
        timezone_str,
        fallback_title,
        fallback_prompt,
        chat_repo=chat_repo,
        locale=locale,
    )
    if proxy_ctx.err_text or proxy_ctx.llm_cfg is None:
        if proxy_ctx.err_text:
            await safe_send_message(
                bot, message.chat.id, proxy_ctx.err_text, reply_to_message_id=message.message_id
            )
        return
    typing_task = asyncio.create_task(_keep_typing_alive(bot, message.chat.id))
    try:
        await _execute_proxy_turn(
            message, bot, session_factory, target_chat_id, proxy_ctx,
            user_query, image_data_url, llm_repo=llm_repo,
            typing_task=typing_task, locale=locale,
        )
    finally:
        await _stop_typing_task(typing_task)


@admin_router.message(F.chat.type == "private")
async def fallback_private(message: Message) -> None:
    bot = message.bot
    locale = resolve_user_locale(message)
    text = t("adm.proxy.fallback_private", locale)
    await safe_send_message(bot, message.chat.id, text, reply_to_message_id=message.message_id)
