"""群组人设设置：文本输入与一键清除。"""

import redis.asyncio as aioredis
from aiogram import F
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from src.bot.filters.admin import SuperAdminFilter
from src.bot.handlers.admin import admin_router
from src.bot.states import AdminPanelInputState
from src.bot.utils.sender import markdown_to_telegram_html, safe_send_message
from src.db.repositories import ChatRepository
from src.db.repositories import chat_repo as default_chat_repo
from src.db.session import SessionFactory

from .group_keyboards import _build_prompt_menu_keyboard, _render_prompt_menu_text
from .keyboards import _build_chat_menu_keyboard, _get_chat_menu_bundle, _refresh_chat_menu
from .utils import _edit_panel, _get_chat_or_alert, _parse_cb_chat_id


@admin_router.callback_query(F.data.startswith("adm:promptmenu:"), SuperAdminFilter())
async def cb_prompt_menu(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
) -> None:
    """打开「🎭 人设配置」二级子面板（查看当前人设、修改或清除）。"""
    await state.clear()
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer("参数解析失败", show_alert=True)
        return
    chat = await _get_chat_or_alert(callback, session_factory, chat_id, chat_repo)
    if not chat:
        return
    if not chat.system_prompt:
        await _edit_panel(
            callback,
            f"🎭 **群组人设配置**\n**{chat.title or '未知群组'}** (`{chat.chat_id}`)\n\n当前为系统默认人设（未自定义）。",
            InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="✏️ 设置人设", callback_data=f"adm:prompt:{chat_id}")],
                    [InlineKeyboardButton(text="🔙 返回群组设置", callback_data=f"adm:menu:{chat_id}")],
                ]
            ),
        )
    else:
        await _edit_panel(callback, _render_prompt_menu_text(chat), _build_prompt_menu_keyboard(chat_id))
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:prompt:"), SuperAdminFilter())
async def cb_prompt_input(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
) -> None:
    """进入人设文本输入状态"""
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer("参数解析失败", show_alert=True)
        return
    chat = await _get_chat_or_alert(callback, session_factory, chat_id, chat_repo)
    if not chat:
        return

    await state.clear()
    await state.set_state(AdminPanelInputState.waiting_prompt)
    await state.update_data(panel_chat_id=chat_id)
    current = (
        f"\n\n当前人设：\n> {chat.system_prompt}"
        if chat.system_prompt
        else "\n\n当前为默认人设（未自定义）。"
    )
    back_cb = f"adm:promptmenu:{chat_id}" if chat.system_prompt else f"adm:menu:{chat_id}"
    await _edit_panel(
        callback,
        f"✏️ **设置群组人设**{current}\n\n请直接发送新的人设文本。\n发送 /cancel 可取消。",
        InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="🔙 返回", callback_data=back_cb)]
            ]
        ),
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:prompt_clear:"), SuperAdminFilter())
async def cb_prompt_clear(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    redis_client: aioredis.Redis | None = None,
) -> None:
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer("参数解析失败", show_alert=True)
        return
    chat = await _get_chat_or_alert(callback, session_factory, chat_id, chat_repo)
    if not chat:
        return
    async with session_factory.begin() as session:
        await chat_repo.update_system_prompt(session, chat_id=chat_id, system_prompt=None)
    await callback.answer("已清除自定义人设，恢复默认")
    await _refresh_chat_menu(callback, session_factory, chat_id, chat_repo, redis_client)


async def _reply_prompt_updated(
    bot,
    reply_chat_id: int,
    session_factory: SessionFactory,
    chat_id: int,
    repo: ChatRepository,
    redis_client: aioredis.Redis | None,
) -> None:
    await safe_send_message(bot, reply_chat_id, f"✅ 群组 `{chat_id}` 的人设已更新。")
    chat, menu_text, llm_model = await _get_chat_menu_bundle(
        session_factory, chat_id, repo, redis_client
    )
    if chat:
        await bot.send_message(
            chat_id=reply_chat_id,
            text=markdown_to_telegram_html(menu_text),
            parse_mode="HTML",
            reply_markup=_build_chat_menu_keyboard(chat, llm_model=llm_model),
        )


@admin_router.message(
    AdminPanelInputState.waiting_prompt,
    SuperAdminFilter(),
    F.chat.type == "private",
    F.text,
)
async def handle_prompt_input(
    message: Message,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    redis_client: aioredis.Redis | None = None,
) -> None:
    bot = message.bot
    data = await state.get_data()
    chat_id = data.get("panel_chat_id")
    new_prompt = (message.text or "").strip()

    if not chat_id:
        await state.clear()
        await safe_send_message(bot, message.chat.id, "⚠️ 输入状态已失效，请重新操作。")
        return
    if not new_prompt:
        await safe_send_message(
            bot,
            message.chat.id,
            "⚠️ 人设文本为空，请重新发送，或发送 /cancel 取消。",
            reply_to_message_id=message.message_id,
        )
        return  # 保持在输入状态，允许重试

    async with session_factory.begin() as session:
        await chat_repo.update_system_prompt(session, chat_id=chat_id, system_prompt=new_prompt)
    await state.clear()
    await _reply_prompt_updated(bot, message.chat.id, session_factory, chat_id, chat_repo, redis_client)
