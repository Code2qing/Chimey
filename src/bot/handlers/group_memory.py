"""群聊内 /groupmemory 命令：全员可查看本群公共常识，群主/群管/超管可增删（Phase 3）。"""

from __future__ import annotations

import html
import re

import redis.asyncio as aioredis
from aiogram import Bot, Router
from aiogram.filters import Filter
from aiogram.types import Message

from src.bot.handlers.persona import check_group_persona_permission
from src.bot.manager import bot_manager
from src.bot.utils.chat_status import get_or_elect_chat_bot, is_chat_active
from src.bot.utils.sender import safe_send_message
from src.db.redis import get_redis_client
from src.db.repositories import ChatRepository, GroupMemoryRepository
from src.db.repositories import chat_repo as default_chat_repo
from src.db.repositories import group_memory_repo as default_gm_repo
from src.db.session import SessionFactory
from src.i18n import extract_telegram_language_code, resolve_chat_locale, t
from src.services.user_memory.constants import (
    DEFAULT_GROUP_MEMORY_CATEGORY,
    GROUP_MEMORY_CATEGORIES,
)
from src.services.user_memory.service import UserMemoryService, user_memory_service

group_memory_router = Router(name="group_memory_router")

_GMEM_CMD_RE = re.compile(r"^/groupmemory(?:@([A-Za-z0-9_]+))?(?:\s+(.*))?$", re.IGNORECASE | re.DOTALL)
_INT64_MAX = 2**63 - 1


def parse_group_memory_add_body(raw_body: str) -> tuple[str, str]:
    """解析 `add [lore|rule|context] 内容` 或 `lore: 内容` 为 (category, content)。"""
    text = (raw_body or "").strip()
    for sep in (":", "：", " "):
        if sep in text:
            head, rest = text.split(sep, 1)
            candidate = head.strip().lower()
            if candidate in GROUP_MEMORY_CATEGORIES and rest.strip():
                return candidate, rest.strip()
    return DEFAULT_GROUP_MEMORY_CATEGORY, text


class GroupMemoryCommandFilter(Filter):
    """匹配已激活群组中的 /groupmemory 命令（裸命令由负责 Bot 独占响应）。"""

    async def __call__(
        self,
        message: Message,
        bot: Bot,
        session_factory: SessionFactory | None = None,
        redis_client: aioredis.Redis | None = None,
    ) -> bool:
        if not message or message.chat.type not in ("group", "supergroup"):
            return False
        is_anon_admin = bool(message.sender_chat and message.sender_chat.id == message.chat.id)
        if not is_anon_admin and (not message.from_user or message.from_user.is_bot):
            return False
        match = _GMEM_CMD_RE.match((message.text or "").strip())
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


async def _has_group_memory_write_perm(bot: Bot, message: Message) -> bool:
    if message.sender_chat and message.sender_chat.id == message.chat.id:
        return True
    if not message.from_user:
        return False
    allowed, _ = await check_group_persona_permission(bot, message.chat.id, message.from_user.id)
    return allowed


@group_memory_router.message(GroupMemoryCommandFilter())
async def cmd_group_memory(
    message: Message,
    bot: Bot,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    gm_repo: GroupMemoryRepository = default_gm_repo,
    service: UserMemoryService = user_memory_service,
) -> None:
    """查看或管理群公共常识：/groupmemory | /groupmemory add ... | /groupmemory del <id>。"""
    async with session_factory() as session:
        chat = await chat_repo.get_chat(session, message.chat.id)
    raw_lang = getattr(chat, "language", None) if chat else None
    locale = resolve_chat_locale(
        raw_lang if isinstance(raw_lang, str) else None,
        client_language_code=extract_telegram_language_code(message),
    )

    match = _GMEM_CMD_RE.match((message.text or "").strip())
    args_str = (match.group(2) or "").strip() if match else ""
    if not args_str:
        await _reply_group_memory_list(bot, message, session_factory, gm_repo, locale)
        return

    parts = args_str.split(None, 1)
    action = parts[0].lower()
    payload = parts[1].strip() if len(parts) > 1 else ""
    if action not in ("add", "del", "delete", "rm") or not payload:
        await safe_send_message(
            bot,
            message.chat.id,
            t("gmem.cmd.usage", locale),
            reply_to_message_id=message.message_id,
            parse_mode="HTML",
        )
        return

    if not await _has_group_memory_write_perm(bot, message):
        await safe_send_message(
            bot,
            message.chat.id,
            t("gmem.cmd.no_perm", locale),
            reply_to_message_id=message.message_id,
            parse_mode=None,
        )
        return

    if action == "add":
        cat, content = parse_group_memory_add_body(payload)
        actor_id = message.from_user.id if message.from_user else None
        async with session_factory.begin() as session:
            created, err = await service.add_group_memory(
                session, chat_id=message.chat.id, content=content, category=cat, created_by_user_id=actor_id
            )
        if err or created is None:
            await safe_send_message(
                bot,
                message.chat.id,
                t("adm.gmem.err.add_failed", locale, reason=html.escape(err or "unknown")),
                reply_to_message_id=message.message_id,
                parse_mode="HTML",
            )
            return
        await safe_send_message(
            bot,
            message.chat.id,
            t(
                "gmem.cmd.added",
                locale,
                id=created.id,
                cat=html.escape(created.category),
                content=html.escape(created.content),
            ),
            reply_to_message_id=message.message_id,
            parse_mode="HTML",
        )
        return

    try:
        target_id = int(payload.lstrip("#"))
    except ValueError:
        target_id = 0
    if target_id < 1 or target_id > _INT64_MAX:
        await safe_send_message(
            bot,
            message.chat.id,
            t("gmem.cmd.usage", locale),
            reply_to_message_id=message.message_id,
            parse_mode="HTML",
        )
        return
    async with session_factory.begin() as session:
        deleted = await gm_repo.soft_delete(session, message.chat.id, target_id)
    text_key = "gmem.cmd.deleted" if deleted else "gmem.cmd.not_found"
    await safe_send_message(
        bot,
        message.chat.id,
        t(text_key, locale, id=target_id),
        reply_to_message_id=message.message_id,
        parse_mode="HTML",
    )


async def _reply_group_memory_list(
    bot: Bot,
    message: Message,
    session_factory: SessionFactory,
    gm_repo: GroupMemoryRepository,
    locale: str,
) -> None:
    async with session_factory() as session:
        items = await gm_repo.list_active(session, message.chat.id)
    if not items:
        await safe_send_message(
            bot,
            message.chat.id,
            t("gmem.cmd.empty", locale),
            reply_to_message_id=message.message_id,
            parse_mode="HTML",
        )
        return
    lines = [t("gmem.cmd.header", locale, count=len(items))]
    for item in items:
        lines.append(
            f"• <code>#{item.id}</code> [{html.escape(item.category)}] {html.escape(item.content)}"
        )
    if await _has_group_memory_write_perm(bot, message):
        lines.append(t("gmem.cmd.footer_admin", locale))
    await safe_send_message(
        bot,
        message.chat.id,
        "\n".join(lines),
        reply_to_message_id=message.message_id,
        parse_mode="HTML",
    )
