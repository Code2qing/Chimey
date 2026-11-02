"""代理对话：FSM 代理问答会话与私聊兜底。"""

import asyncio
import logging

import litellm
from aiogram import F
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from sqlalchemy.ext.asyncio import AsyncSession

from src.bot.filters.admin import SuperAdminFilter
from src.bot.handlers.admin import admin_router
from src.bot.states import AdminProxyChatState
from src.bot.utils.media import extract_and_download_photo, extract_target_photo
from src.bot.utils.sender import (
    markdown_to_telegram_html,
    resolve_telegram_message_links,
    safe_send_message,
)
from src.db.repositories import ChatRepository
from src.db.repositories import chat_repo as default_chat_repo
from src.db.repositories import llm_repo as default_llm_repo
from src.services.agent import AgentService
from src.services.billing import LLMCallUsage
from src.services.llm_config import LLMConfigError, resolve_chat_llm_config
from src.services.memory import MemoryService

from .keyboards import _build_proxy_chat_keyboard
from .utils import _keep_typing_alive

logger = logging.getLogger("memoflow.admin.proxy")


async def _safe_log_proxy_usage(
    session: AsyncSession,
    target_chat_id: int,
    user_id: int | None,
    message_id: int,
    records: list[LLMCallUsage],
) -> None:
    if not records:
        return
    try:
        for rec in records:
            await default_llm_repo.record_usage(
                session=session,
                chat_id=target_chat_id,
                user_id=user_id,
                message_id=message_id,
                scene="admin_proxy",
                counts_toward_quota=False,
                provider_name=rec.provider_name,
                model_key=rec.model_key,
                prompt_tokens=rec.prompt_tokens,
                cached_tokens=rec.cached_tokens,
                completion_tokens=rec.completion_tokens,
                credits_cost=rec.credits_cost,
            )
        await session.commit()
    except Exception as exc:
        logger.warning("记录超管代理对话积分流水异常 (chat=%s): %s", target_chat_id, exc)
        try:
            await session.rollback()
        except Exception:
            pass


@admin_router.callback_query(F.data.startswith("proxy_chat:"), SuperAdminFilter())
async def cb_select_proxy_chat(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
) -> None:
    """响应内联按钮点击，进入指定群组的代理会话状态"""
    try:
        target_chat_id = int(callback.data.split(":")[1])
    except (ValueError, IndexError):
        await callback.answer("参数解析失败", show_alert=True)
        return

    repo = chat_repo or default_chat_repo
    chat_rec = await repo.get_chat(session, target_chat_id)
    if not chat_rec:
        await callback.answer("未找到该群组记录", show_alert=True)
        return

    await state.clear()
    await state.set_state(AdminProxyChatState.chatting)
    await state.update_data(
        target_chat_id=chat_rec.chat_id,
        target_chat_title=chat_rec.title or f"Chat {chat_rec.chat_id}",
        timezone=chat_rec.timezone or "Asia/Shanghai",
        custom_prompt=chat_rec.system_prompt,
    )

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="❌ 退出会话", callback_data="proxy_exit"),
                InlineKeyboardButton(text="🔄 切换群组", callback_data="proxy_switch"),
            ]
        ]
    )

    confirm_text = (
        f"🟢 **已进入【{chat_rec.title}】的代理会话模式！**\n\n"
        f"- **目标群 ID**：`{chat_rec.chat_id}`\n"
        f"- **群组时区**：`{chat_rec.timezone}`\n"
        f"- **自定义人设**：{'已生效' if chat_rec.system_prompt else '默认'}\n\n"
        f"💬 接下来您在此私聊中发送的任何文字，都将直接调取该群的历史记忆与人设进行问答。\n\n"
        f"👉 发送 /exit、/cancel 或点击下方按钮随时退出。"
    )
    if callback.message:
        await callback.message.edit_text(
            markdown_to_telegram_html(confirm_text), parse_mode="HTML", reply_markup=kb
        )
    await callback.answer(f"已切换至 {chat_rec.title}")


@admin_router.callback_query(F.data == "proxy_exit", SuperAdminFilter())
async def cb_exit_proxy_chat(
    callback: CallbackQuery,
    state: FSMContext,
) -> None:
    """通过按钮退出代理会话模式"""
    data = await state.get_data()
    title = data.get("target_chat_title", "群组")
    await state.clear()
    if callback.message:
        await callback.message.edit_text(
            f"🔴 已退出【{title}】的代理会话模式，恢复管理员普通控制台。"
        )
    await callback.answer("已退出会话模式")


@admin_router.callback_query(F.data == "proxy_switch", SuperAdminFilter())
async def cb_switch_proxy_chat(
    callback: CallbackQuery,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
) -> None:
    """重新展示群组列表供管理员切换"""
    repo = chat_repo or default_chat_repo
    chats = await repo.list_all_chats(session)
    if not chats:
        await callback.answer("无可用群组", show_alert=True)
        return
    kb = _build_proxy_chat_keyboard(chats)
    if callback.message:
        await callback.message.edit_text("👑 **请选择要切换进入的目标群组：**", reply_markup=kb)
    await callback.answer()


@admin_router.callback_query(F.data == "proxy_cancel", SuperAdminFilter())
async def cb_cancel_proxy_chat(callback: CallbackQuery) -> None:
    """取消群组选择"""
    if callback.message:
        await callback.message.edit_text("已取消选择。")
    await callback.answer()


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
    session: AsyncSession,
    agent_service: AgentService | None = None,
    memory_service: MemoryService | None = None,
) -> None:
    """处于群组代理状态下，将管理员在私聊的发言代入目标群组执行问答，并严格将结果发回私聊"""
    bot = message.bot
    data = await state.get_data()
    target_chat_id = data.get("target_chat_id")
    target_chat_title = data.get("target_chat_title", "群聊")
    timezone_str = data.get("timezone", "Asia/Shanghai")
    custom_system_prompt = data.get("custom_prompt")

    if not target_chat_id:
        await state.clear()
        await safe_send_message(
            bot,
            message.chat.id,
            "⚠️ 会话状态已失效，已退出代理模式。请重新发送 /chat 选择群组。",
            reply_to_message_id=message.message_id,
        )
        return

    raw_text = (message.text or message.caption or "").strip()
    image_data_url = await extract_and_download_photo(bot, message)

    # 消息附带了图片但下载失败时，直接向管理员回复提示，不调用 LLM 浪费 Token
    if extract_target_photo(message) is not None and not image_data_url:
        await safe_send_message(
            bot=bot,
            chat_id=message.chat.id,
            text="⚠️ 图片获取失败，请稍后重新发送图片重试。",
            reply_to_message_id=message.message_id,
        )
        return

    if raw_text:
        user_query = raw_text
    elif image_data_url:
        user_query = "请帮我查看并分析这张图片。"
    else:
        user_query = "你好！"

    # 代理目标群问答沿用目标群的按群 LLM 配置；配置损坏直接报错
    llm_cfg = None
    if agent_service is None:
        try:
            llm_cfg = await resolve_chat_llm_config(
                session, target_chat_id, default_chat_repo
            )
        except LLMConfigError as exc:
            await safe_send_message(
                bot, message.chat.id, f"⚠️ {exc}", reply_to_message_id=message.message_id
            )
            return

    mem_svc = memory_service or MemoryService()
    agt_svc = agent_service or AgentService(
        model=llm_cfg.model,
        api_key=llm_cfg.api_key,
        api_base=llm_cfg.api_base,
        reasoning_effort=llm_cfg.reasoning_effort,
        vision_service=llm_cfg.vision.service if llm_cfg.vision else None,
        vision_mode=llm_cfg.vision.mode if llm_cfg.vision else None,
        supports_vision=llm_cfg.supports_vision,
        pricing=llm_cfg.pricing,
    )
    is_custom_llm = bool(llm_cfg and llm_cfg.is_custom)

    # 1. 获取目标群的记忆流水
    recent_context = await mem_svc.build_working_memory(
        session=session,
        chat_id=target_chat_id,
        timezone_str=timezone_str,
    )

    # 2. 启动私聊 Typing 动画保活
    typing_task = asyncio.create_task(_keep_typing_alive(bot, message.chat.id))

    sender = message.from_user
    sender_name = (sender.full_name or sender.username or "Admin") if sender else "Admin"

    bot_info = await bot.get_me()
    bot_name = bot_info.full_name or bot_info.username or "Memoflow"

    try:
        try:
            reply_content = await agt_svc.chat(
                session=session,
                chat_id=target_chat_id,
                chat_title=target_chat_title,
                timezone_str=timezone_str,
                user_query=user_query,
                recent_context=recent_context,
                custom_system_prompt=custom_system_prompt,
                sender_name=sender_name,
                bot_name=bot_name,
                image_data_url=image_data_url,
            )
        except Exception as exc:
            partial_resp = getattr(agt_svc, "last_response", None)
            partial_records = list(getattr(partial_resp, "usage_records", None) or [])
            await _safe_log_proxy_usage(
                session,
                target_chat_id,
                sender.id if sender else None,
                message.message_id,
                partial_records,
            )
            if isinstance(exc, litellm.AuthenticationError) and is_custom_llm:
                await safe_send_message(
                    bot,
                    message.chat.id,
                    "⚠️ 目标群 LLM 配置的 API Key 已失效（无效或欠费），请检查该群的 LLM 配置。",
                    reply_to_message_id=message.message_id,
                )
                return
            raise

        records: list[LLMCallUsage] = list(
            getattr(reply_content, "usage_records", None) or []
        )
        await _safe_log_proxy_usage(
            session,
            target_chat_id,
            sender.id if sender else None,
            message.message_id,
            records,
        )

        reply_content = resolve_telegram_message_links(
            text=str(reply_content),
            chat_id=target_chat_id,
        )

        # 3. 严格发回管理员私聊窗口，绝不打扰真实群聊
        await safe_send_message(
            bot=bot,
            chat_id=message.chat.id,
            text=reply_content,
            reply_to_message_id=message.message_id,
            parse_mode="HTML",
        )
    finally:
        typing_task.cancel()
        try:
            await typing_task
        except asyncio.CancelledError:
            pass


@admin_router.message(F.chat.type == "private")
async def fallback_private(message: Message) -> None:
    bot = message.bot
    text = (
        "👋 您好！我是 **Memoflow** 群聊时空记忆智能体。\n\n"
        "💡 请将我添加到群组中并在群聊中使用。\n"
        "⚠️ 私聊管理功能仅对超级管理员开放。"
    )
    await safe_send_message(bot, message.chat.id, text, reply_to_message_id=message.message_id)
