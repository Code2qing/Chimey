from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING

import redis.asyncio as aioredis

from src.bot.manager import bot_manager
from src.bot.utils.chat_status import is_chat_active
from src.config import settings
from src.services.global_config import get_global_config
from src.utils.stream import retention_minid

if TYPE_CHECKING:
    from telethon import TelegramClient

_ASK_CMD_RE = re.compile(r"^/ask(?:\s|$|@)", flags=re.IGNORECASE)


def _is_userbot_invocation(text: str, is_sender_bot: bool) -> bool:
    """判定 Userbot 捕获的人类消息是否正在显式呼叫纳管 Bot（/ask 或 @bot_username）。"""
    if is_sender_bot:
        return False
    cleaned = text.strip()
    if not cleaned:
        return False
    if _ASK_CMD_RE.match(cleaned):
        return True
    lowered = cleaned.lower()
    return any(f"@{uname}" in lowered for uname in bot_manager.get_known_usernames())


class TelethonUserbotListener:
    """Telethon MTProto 旁路监听器（可捕获第三方 Bot 与全量发言）

    根据群组导入源配置 (tg:chat:{chat_id}:source) 排他监听。
    若群组源设置为 'userbot'，则捕获该群消息并推入统一 Redis Stream 供入库消费。
    """

    def __init__(
        self,
        redis_client: aioredis.Redis,
        stream_key: str | None = None,
        client: TelegramClient | None = None,
    ):
        self.redis = redis_client
        self.stream_key = stream_key or settings.REDIS_STREAM_KEY
        if client:
            self.client = client
        elif settings.TELETHON_API_ID and settings.TELETHON_API_HASH:
            from telethon import TelegramClient

            self.client = TelegramClient(
                settings.TELETHON_SESSION,
                settings.TELETHON_API_ID,
                settings.TELETHON_API_HASH,
            )
        else:
            self.client = None

    async def start(self) -> None:
        if not self.client:
            print("[Userbot Warning] Telethon client is not configured, skipping userbot start.")
            return

        from telethon import events

        await self.client.start(phone=settings.TELETHON_PHONE)
        print("[Userbot] Telethon MTProto listener started successfully.")

        @self.client.on(events.NewMessage)
        async def on_new_message(event):
            if not (event.is_group or event.is_channel):
                return

            chat_id = event.chat_id

            # 检查群组是否激活
            if not await is_chat_active(self.redis, chat_id):
                return

            # 检查群组是否指定从 userbot 导入消息
            source = await self.redis.get(f"tg:chat:{chat_id}:source")
            if source not in (b"userbot", "userbot"):
                return

            sender = await event.get_sender()
            full_name = (
                f"{getattr(sender, 'first_name', '') or ''} {getattr(sender, 'last_name', '') or ''}".strip()
                if sender
                else "Unknown"
            )
            username = getattr(sender, "username", "") or ""
            is_bot = "1" if getattr(sender, "bot", False) else "0"

            media_type = "text"
            text_content = event.raw_text or ""
            media_meta = {}

            if event.photo:
                media_type = "photo"
                text_content = text_content or "[图片]"
            elif event.document:
                media_type = "document"
                file_name = event.file.name if event.file else "未知文件"
                media_meta = {
                    "file_name": file_name,
                    "file_size": event.file.size if event.file else 0,
                }
                text_content = text_content or f"[文档: {file_name}]"
            elif event.voice:
                media_type = "voice"
                text_content = text_content or "[语音留言]"

            if getattr(sender, "bot", False):
                media_meta["is_external_bot"] = True

            is_invocation = (
                "1"
                if _is_userbot_invocation(text_content, bool(getattr(sender, "bot", False)))
                else "0"
            )

            payload = {
                "chat_id": str(chat_id),
                "chat_title": getattr(event.chat, "title", "") or "Telegram Group",
                "message_id": str(event.id),
                "user_id": str(event.sender_id or 0),
                "username": username,
                "full_name": full_name or "Unknown",
                "reply_to_message_id": (
                    str(event.reply_to_msg_id) if event.reply_to_msg_id else ""
                ),
                "text": text_content,
                "media_type": media_type,
                "media_meta": json.dumps(media_meta, ensure_ascii=False),
                "created_at": event.date.isoformat(),
                "is_bot": is_bot,
                "is_self": "0",
                "is_invocation": is_invocation,
            }

            # 统一推入同一个 Redis Stream，复用批量持久化流水线
            # 写入时按时间裁剪 (MINID)，只保留最近 N 天的消息，防止 stream 无限增长
            await self.redis.xadd(
                self.stream_key,
                payload,
                minid=retention_minid(get_global_config().redis_stream_retention_days),
                approximate=True,
            )

    async def stop(self) -> None:
        if self.client and self.client.is_connected():
            await self.client.disconnect()
