"""群友 /memory 命令（群内隐私引导 Deep Link）与私聊自助管理记忆回调处理器。"""

from __future__ import annotations

import html
import re

import redis.asyncio as aioredis
from aiogram import Bot, F, Router
from aiogram.filters import Filter
from aiogram.types import CallbackQuery, Message

from src.bot.handlers.admin.utils import _edit_panel, _send_panel_message
from src.bot.handlers.user_memory_panel import (
    build_group_memory_deeplink_keyboard,
    build_user_memory_clear_confirm_keyboard,
    build_user_memory_dm_keyboard,
    render_user_memory_dm_text,
)
from src.bot.manager import bot_manager
from src.bot.utils.chat_status import get_or_elect_chat_bot, is_chat_active
from src.bot.utils.sender import safe_send_message
from src.db.redis import get_redis_client
from src.db.repositories import ChatRepository, UserMemoryRepository
from src.db.repositories import chat_repo as default_chat_repo
from src.db.repositories import user_memory_repo as default_um_repo
from src.db.session import SessionFactory
from src.i18n import extract_telegram_language_code, resolve_chat_locale, resolve_user_locale, t
from src.services.user_memory.constants import STATUS_ACTIVE, STATUS_DELETED, mode_is_enabled

user_memory_router = Router(name="user_memory_router")

_MEMORY_CMD_RE = re.compile(r"^/memory(?:@([A-Za-z0-9_]+))?(?:\s|$)", re.IGNORECASE)
_MEM_START_ARG_RE = re.compile(r"^mem_(-?\d+)$")
_INT64_MIN = -(2**63)
_INT64_MAX = 2**63 - 1


def _parse_int64(raw: str, *, min_val: int = _INT64_MIN, max_val: int = _INT64_MAX) -> int | None:
    try:
        val = int(raw)
    except ValueError:
        return None
    return val if min_val <= val <= max_val else None


def parse_memory_deeplink_chat_id(start_args: str | None) -> int | None:
    """解析 /start mem_<chat_id> 参数（含 int64 溢出保护），非匹配返回 None。"""
    if not isinstance(start_args, str):
        return None
    m = _MEM_START_ARG_RE.match(start_args.strip())
    if not m:
        return None
    return _parse_int64(m.group(1))


class GroupMemorySelfCommandFilter(Filter):
    """匹配已激活群组中普通成员触发的 /memory 或 /memory@bot 命令。"""

    async def __call__(
        self,
        message: Message,
        bot: Bot,
        session_factory: SessionFactory | None = None,
        redis_client: aioredis.Redis | None = None,
    ) -> bool:
        if not message or message.chat.type not in ("group", "supergroup"):
            return False
        if not message.from_user or message.from_user.is_bot:
            return False
        match = _MEMORY_CMD_RE.match((message.text or "").strip())
        if not match:
            return False
        r = redis_client or get_redis_client()
        if not await is_chat_active(r, message.chat.id, session_factory=session_factory):
            return False
        target_username = (match.group(1) or "").lower()
        if target_username:
            bot_username = ((await bot.me()).username or "").lower()
            return bool(bot_username and target_username == bot_username)
        if not bot_manager.is_bot_active(bot.id):
            return False
        assigned = await get_or_elect_chat_bot(
            r,
            message.chat.id,
            bot.id,
            session_factory=session_factory,
            title=message.chat.title or "Telegram Group",
            is_active_fn=bot_manager.is_bot_active,
        )
        return assigned == bot.id


@user_memory_router.message(GroupMemorySelfCommandFilter())
async def cmd_group_memory_self(
    message: Message,
    bot: Bot,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    um_repo: UserMemoryRepository = default_um_repo,
) -> None:
    """群内发送 /memory：绝不公屏打印记忆，仅回复跳转 Bot 私聊的隐私 Deep Link 按钮。"""
    sender_uid = message.from_user.id if message.from_user else None
    async with session_factory() as session:
        chat = await chat_repo.get_chat(session, message.chat.id)
        has_existing = bool(
            sender_uid is not None
            and chat is not None
            and not mode_is_enabled(getattr(chat, "user_memory_mode", None))
            and await um_repo.list_active_for_user(session, message.chat.id, sender_uid)
        )
    raw_lang = getattr(chat, "language", None) if chat else None
    locale = resolve_chat_locale(
        raw_lang if isinstance(raw_lang, str) else None,
        client_language_code=extract_telegram_language_code(message),
    )
    raw_mode = getattr(chat, "user_memory_mode", None) if chat else None
    if not mode_is_enabled(raw_mode if isinstance(raw_mode, str) else None) and not has_existing:
        await safe_send_message(
            bot,
            message.chat.id,
            t("umem.group.disabled", locale),
            reply_to_message_id=message.message_id,
            parse_mode=None,
        )
        return
    bot_username = (await bot.me()).username or ""
    if not bot_username:
        return
    kb = build_group_memory_deeplink_keyboard(bot_username, message.chat.id, locale=locale)
    await _send_panel_message(
        bot,
        message.chat.id,
        t("umem.group.prompt", locale),
        reply_markup=kb,
        is_html=False,
        reply_to_message_id=message.message_id,
    )


async def _user_has_group_presence(
    session, chat_id: int, user_id: int, um_repo: UserMemoryRepository = default_um_repo
) -> bool:
    """校验该用户在目标群发过言或已有记忆记录，防止通过猜测 chat_id 探测陌生群名。"""
    return await um_repo.user_has_group_presence(session, chat_id, user_id)


async def _load_dm_panel_payload(
    session_factory: SessionFactory,
    chat_id: int,
    user_id: int,
    page: int,
    *,
    locale: str,
    chat_repo: ChatRepository = default_chat_repo,
    um_repo: UserMemoryRepository = default_um_repo,
) -> tuple[str | None, object | None, int]:
    async with session_factory() as session:
        chat = await chat_repo.get_chat(session, chat_id)
        if chat is None or not await _user_has_group_presence(session, chat_id, user_id):
            return None, None, 0
        memories = await um_repo.list_active_for_user(session, chat_id, user_id)
        setting = await um_repo.get_setting(session, chat_id, user_id)
        title = chat.title or f"Chat {chat_id}"
    text, page_items, cur_page, total_pages = render_user_memory_dm_text(
        chat_title=title, memories=memories, setting=setting, page=page, locale=locale
    )
    kb = build_user_memory_dm_keyboard(
        chat_id=chat_id,
        page_items=page_items,
        setting=setting,
        cur_page=cur_page,
        total_pages=total_pages,
        has_any_memories=bool(memories),
        locale=locale,
    )
    return text, kb, len(memories)


async def open_user_memory_dm_panel(
    message: Message,
    chat_id: int,
    session_factory: SessionFactory,
    *,
    chat_repo: ChatRepository = default_chat_repo,
    um_repo: UserMemoryRepository = default_um_repo,
) -> None:
    """在私聊中打开目标群组的个人记忆自助管理面板（由 /start mem_<chat_id> 调用）。"""
    locale = resolve_user_locale(message)
    user_id = message.from_user.id if message.from_user else 0
    text, kb, _total = await _load_dm_panel_payload(
        session_factory, chat_id, user_id, page=0, locale=locale, chat_repo=chat_repo, um_repo=um_repo
    )
    if text is None or kb is None:
        await safe_send_message(
            message.bot,
            message.chat.id,
            t("umem.dm.no_access", locale),
            reply_to_message_id=message.message_id,
            parse_mode=None,
        )
        return
    await _send_panel_message(
        message.bot, message.chat.id, text, reply_markup=kb, is_html=True
    )


async def _refresh_dm_panel(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    chat_id: int,
    page: int,
    *,
    locale: str,
    chat_repo: ChatRepository = default_chat_repo,
    um_repo: UserMemoryRepository = default_um_repo,
) -> bool:
    user_id = callback.from_user.id if callback.from_user else 0
    text, kb, _ = await _load_dm_panel_payload(
        session_factory, chat_id, user_id, page=page, locale=locale, chat_repo=chat_repo, um_repo=um_repo
    )
    if text is None or kb is None:
        await callback.answer(t("umem.dm.no_access", locale), show_alert=True)
        return False
    await _edit_panel(callback, text, kb, is_html=True)
    return True


@user_memory_router.callback_query(F.data == "umem:noop", F.message.chat.type == "private")
async def cb_umem_noop(callback: CallbackQuery) -> None:
    await callback.answer()


@user_memory_router.callback_query(F.data.startswith("umem:p:"), F.message.chat.type == "private")
async def cb_umem_page(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    um_repo: UserMemoryRepository = default_um_repo,
) -> None:
    locale = resolve_user_locale(callback)
    parts = (callback.data or "").split(":")
    if len(parts) < 4:
        await callback.answer(t("adm.err.invalid_param", locale), show_alert=True)
        return
    chat_id = _parse_int64(parts[2])
    page = _parse_int64(parts[3], min_val=0, max_val=10000)
    if chat_id is None or page is None:
        await callback.answer(t("adm.err.invalid_param", locale), show_alert=True)
        return
    if await _refresh_dm_panel(
        callback, session_factory, chat_id, page, locale=locale, chat_repo=chat_repo, um_repo=um_repo
    ):
        await callback.answer()


@user_memory_router.callback_query(F.data.startswith("umem:del:"), F.message.chat.type == "private")
async def cb_umem_delete(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    um_repo: UserMemoryRepository = default_um_repo,
) -> None:
    locale = resolve_user_locale(callback)
    parts = (callback.data or "").split(":")
    if len(parts) < 5 or not callback.from_user:
        await callback.answer(t("adm.err.invalid_param", locale), show_alert=True)
        return
    chat_id = _parse_int64(parts[2])
    mem_id = _parse_int64(parts[3], min_val=1)
    page = _parse_int64(parts[4], min_val=0, max_val=10000)
    if chat_id is None or mem_id is None or page is None:
        await callback.answer(t("adm.err.invalid_param", locale), show_alert=True)
        return
    uid = callback.from_user.id
    deleted = False
    async with session_factory.begin() as session:
        mem = await um_repo.get_by_id(session, chat_id, mem_id)
        if mem is not None and mem.status == STATUS_ACTIVE and int(mem.user_id) == uid:
            await um_repo.mark_status(session, chat_id, [mem_id], STATUS_DELETED)
            deleted = True
    toast = t("umem.dm.toast.deleted", locale, id=mem_id) if deleted else t("umem.dm.toast.not_found", locale)
    if await _refresh_dm_panel(
        callback, session_factory, chat_id, page, locale=locale, chat_repo=chat_repo, um_repo=um_repo
    ):
        await callback.answer(toast)


@user_memory_router.callback_query(
    F.data.startswith(("umem:tauto:", "umem:tmem:")), F.message.chat.type == "private"
)
async def cb_umem_toggle_setting(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    um_repo: UserMemoryRepository = default_um_repo,
) -> None:
    locale = resolve_user_locale(callback)
    parts = (callback.data or "").split(":")
    if len(parts) < 4 or not callback.from_user:
        await callback.answer(t("adm.err.invalid_param", locale), show_alert=True)
        return
    action = parts[1]
    chat_id = _parse_int64(parts[2])
    page = _parse_int64(parts[3], min_val=0, max_val=10000)
    if chat_id is None or page is None:
        await callback.answer(t("adm.err.invalid_param", locale), show_alert=True)
        return
    uid = callback.from_user.id
    async with session_factory.begin() as session:
        if not await _user_has_group_presence(session, chat_id, uid):
            await callback.answer(t("umem.dm.no_access", locale), show_alert=True)
            return
        cur = await um_repo.get_setting(session, chat_id, uid)
        if action == "tauto":
            cur_val = cur.auto_extract_enabled if cur else True
            await um_repo.upsert_setting(session, chat_id, uid, auto_extract_enabled=not cur_val)
        else:
            cur_val = cur.memory_enabled if cur else True
            await um_repo.upsert_setting(session, chat_id, uid, memory_enabled=not cur_val)
    if await _refresh_dm_panel(
        callback, session_factory, chat_id, page, locale=locale, chat_repo=chat_repo, um_repo=um_repo
    ):
        await callback.answer(t("umem.dm.toast.setting_saved", locale))


@user_memory_router.callback_query(F.data.startswith("umem:clr:"), F.message.chat.type == "private")
async def cb_umem_clear_prompt(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    um_repo: UserMemoryRepository = default_um_repo,
) -> None:
    locale = resolve_user_locale(callback)
    parts = (callback.data or "").split(":")
    if len(parts) < 3 or not callback.from_user:
        await callback.answer(t("adm.err.invalid_param", locale), show_alert=True)
        return
    chat_id = _parse_int64(parts[2])
    if chat_id is None:
        await callback.answer(t("adm.err.invalid_param", locale), show_alert=True)
        return
    uid = callback.from_user.id
    async with session_factory() as session:
        chat = await chat_repo.get_chat(session, chat_id)
        if chat is None or not await _user_has_group_presence(session, chat_id, uid):
            await callback.answer(t("umem.dm.no_access", locale), show_alert=True)
            return
        mems = await um_repo.list_active_for_user(session, chat_id, uid)
        title = chat.title or f"Chat {chat_id}"
    await _edit_panel(
        callback,
        t("umem.dm.confirm_clear_text", locale, title=html.escape(title), total=len(mems)),
        build_user_memory_clear_confirm_keyboard(chat_id, locale=locale),
        is_html=True,
    )
    await callback.answer()


@user_memory_router.callback_query(F.data.startswith("umem:clry:"), F.message.chat.type == "private")
async def cb_umem_clear_confirm(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    um_repo: UserMemoryRepository = default_um_repo,
) -> None:
    locale = resolve_user_locale(callback)
    parts = (callback.data or "").split(":")
    if len(parts) < 3 or not callback.from_user:
        await callback.answer(t("adm.err.invalid_param", locale), show_alert=True)
        return
    chat_id = _parse_int64(parts[2])
    if chat_id is None:
        await callback.answer(t("adm.err.invalid_param", locale), show_alert=True)
        return
    uid = callback.from_user.id
    async with session_factory.begin() as session:
        if not await _user_has_group_presence(session, chat_id, uid):
            await callback.answer(t("umem.dm.no_access", locale), show_alert=True)
            return
        cleared = await um_repo.clear_user_memories(session, chat_id, uid)
    if await _refresh_dm_panel(
        callback, session_factory, chat_id, 0, locale=locale, chat_repo=chat_repo, um_repo=um_repo
    ):
        await callback.answer(t("umem.dm.toast.cleared", locale, count=cleared))
