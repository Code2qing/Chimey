from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import redis.asyncio as aioredis
from aiogram import F, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import Message
from sqlalchemy.ext.asyncio import AsyncSession

from src.bot.filters.admin import SuperAdminFilter
from src.bot.utils.sender import safe_send_message
from src.db.redis import get_redis_client
from src.db.repositories import (
    ChatRepository,
)
from src.db.repositories import (
    chat_repo as default_chat_repo,
)

admin_router = Router(name="admin_router")


def parse_chat_id_and_arg(args_str: str | None) -> tuple[int | None, str | None]:
    """解析命令行参数中的群组 ID 与附加参数"""
    if not args_str:
        return None, None
    parts = args_str.strip().split(maxsplit=1)
    try:
        chat_id = int(parts[0])
    except ValueError:
        return None, None
    extra = parts[1].strip() if len(parts) > 1 else None
    return chat_id, extra


@admin_router.message(Command("start"), SuperAdminFilter())
async def cmd_admin_start(message: Message) -> None:
    bot = message.bot
    text = (
        "👑 **超级管理员控制台 (Memoflow)**\n\n"
        "您已登录超管后台，可在此私聊对已接入的群组进行配置。\n\n"
        "🛠 **管理指令列表**：\n"
        "- `/chats` - 列出所有已记录群组及其配置状态\n"
        "- `/set_active <chat_id> <true|false>` - 启用或停用指定群组\n"
        "- `/timezone <chat_id> <时区>` - 设定群组时区 (如 `Asia/Shanghai`, `UTC`)\n"
        "- `/set_prompt <chat_id> [人设]` - 自定义群组人设 (不填人设则清除)\n"
        "- `/set_source <chat_id> <bot|userbot>` - 切换群组消息导入通道 (默认 `bot`)\n"
        "- `/stats <chat_id>` - 查看指定群组的记忆统计与配置"
    )
    await safe_send_message(bot, message.chat.id, text, reply_to_message_id=message.message_id)


@admin_router.message(Command("start"), F.chat.type == "private")
async def cmd_user_start(message: Message) -> None:
    bot = message.bot
    text = (
        "👋 您好！我是 **Memoflow**，Telegram 群聊专属时空记忆智能体。\n\n"
        "✨ **核心功能**：\n"
        "1. **精准时空感知**：支持相对时间推算、群聊记忆溯源；\n"
        "2. **分级长程记忆**：短期引用树溯源与长期会话分块检索；\n"
        "3. **全模态元数据记忆**：记录文本、图片、语音、文档与转发信息。\n\n"
        "💡 **使用方法**：\n"
        "请将我添加到您的 Telegram 群组中并在群内 `@机器人` 或回复我的消息进行对话。\n\n"
        "⚠️ 注：系统管理与配置功能仅限超级管理员在私聊中使用。"
    )
    await safe_send_message(bot, message.chat.id, text, reply_to_message_id=message.message_id)


@admin_router.message(Command("chats"), SuperAdminFilter())
async def cmd_chats(
    message: Message,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
) -> None:
    bot = message.bot
    repo = chat_repo or default_chat_repo
    chats = await repo.list_all_chats(session)

    if not chats:
        await safe_send_message(
            bot,
            message.chat.id,
            "📋 当前暂无任何已记录的群组。",
            reply_to_message_id=message.message_id,
        )
        return

    lines = ["📋 **已托管群组列表**\n"]
    for idx, c in enumerate(chats, 1):
        status_tag = "🟢 已启用" if c.is_active else "🔴 未启用"
        prompt_tag = "已设置" if c.system_prompt else "默认"
        lines.append(
            f"{idx}. **{c.title}** (`{c.chat_id}`)\n"
            f"   状态: {status_tag} (`is_active={c.is_active}`)\n"
            f"   时区: `{c.timezone}` | 导入源: `{c.ingestion_source}` | 人设: {prompt_tag}"
        )

    text = "\n\n".join(lines)
    await safe_send_message(bot, message.chat.id, text, reply_to_message_id=message.message_id)


@admin_router.message(Command("set_active"), SuperAdminFilter())
async def cmd_set_active(
    message: Message,
    command: CommandObject,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
    redis_client: aioredis.Redis | None = None,
) -> None:
    bot = message.bot
    chat_id, val = parse_chat_id_and_arg(command.args)

    if (
        chat_id is None
        or val is None
        or val.lower() not in ("true", "false", "1", "0", "on", "off", "enable", "disable")
    ):
        await safe_send_message(
            bot,
            message.chat.id,
            "⚠️ 参数格式错误。\n使用方法：`/set_active <chat_id> <true|false>`\n例如：`/set_active -1001234567890 true`",
            reply_to_message_id=message.message_id,
        )
        return

    is_active = val.lower() in ("true", "1", "on", "enable")
    r = redis_client or get_redis_client()
    repo = chat_repo or default_chat_repo

    await repo.update_is_active(session, chat_id=chat_id, is_active=is_active)
    await session.commit()
    await r.set(f"tg:chat:{chat_id}:is_active", "1" if is_active else "0")

    status_str = "🟢 已启用 (活跃)" if is_active else "🔴 已停用 (暂停入库与问答)"
    await safe_send_message(
        bot,
        message.chat.id,
        f"✅ 已成功将群组 `{chat_id}` 的状态更新为：{status_str}",
        reply_to_message_id=message.message_id,
    )


@admin_router.message(Command("timezone"), SuperAdminFilter())
async def cmd_timezone(
    message: Message,
    command: CommandObject,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
) -> None:
    bot = message.bot
    chat_id, tz_str = parse_chat_id_and_arg(command.args)

    if chat_id is None or not tz_str:
        await safe_send_message(
            bot,
            message.chat.id,
            "⚠️ 参数格式错误。\n使用方法：`/timezone <chat_id> <时区>`\n例如：`/timezone -1001234567890 Asia/Shanghai`",
            reply_to_message_id=message.message_id,
        )
        return

    try:
        ZoneInfo(tz_str)
    except ZoneInfoNotFoundError:
        await safe_send_message(
            bot,
            message.chat.id,
            f"❌ 无效的时区名称: `{tz_str}`。常见示例：`Asia/Shanghai`、`UTC`、`America/New_York`",
            reply_to_message_id=message.message_id,
        )
        return

    repo = chat_repo or default_chat_repo
    await repo.update_timezone(session, chat_id=chat_id, timezone=tz_str)
    await session.commit()

    await safe_send_message(
        bot,
        message.chat.id,
        f"✅ 已成功将群组 `{chat_id}` 的时区更新为：`{tz_str}`",
        reply_to_message_id=message.message_id,
    )


@admin_router.message(Command("set_prompt"), SuperAdminFilter())
async def cmd_set_prompt(
    message: Message,
    command: CommandObject,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
) -> None:
    bot = message.bot
    chat_id, new_prompt = parse_chat_id_and_arg(command.args)

    if chat_id is None:
        await safe_send_message(
            bot,
            message.chat.id,
            "⚠️ 参数格式错误。\n使用方法：`/set_prompt <chat_id> [人设文本]`\n若不填写人设文本，则清除自定义人设并恢复默认。\n例如：`/set_prompt -1001234567890 你是一个专业的助手`",
            reply_to_message_id=message.message_id,
        )
        return

    repo = chat_repo or default_chat_repo

    if not new_prompt:
        await repo.update_system_prompt(session, chat_id=chat_id, system_prompt=None)
        await session.commit()
        await safe_send_message(
            bot,
            message.chat.id,
            f"✅ 已清除群组 `{chat_id}` 的自定义人设提示词，恢复默认系统设定。",
            reply_to_message_id=message.message_id,
        )
        return

    await repo.update_system_prompt(session, chat_id=chat_id, system_prompt=new_prompt)
    await session.commit()
    await safe_send_message(
        bot,
        message.chat.id,
        f"✅ 已成功更新群组 `{chat_id}` 的自定义人设：\n\n> {new_prompt}",
        reply_to_message_id=message.message_id,
    )


@admin_router.message(Command("set_source"), SuperAdminFilter())
async def cmd_set_source(
    message: Message,
    command: CommandObject,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
    redis_client: aioredis.Redis | None = None,
) -> None:
    bot = message.bot
    chat_id, source_str = parse_chat_id_and_arg(command.args)

    if chat_id is None or not source_str or source_str.lower() not in ("bot", "userbot"):
        await safe_send_message(
            bot,
            message.chat.id,
            "⚠️ 参数格式错误。\n使用方法：`/set_source <chat_id> <bot|userbot>`\n例如：`/set_source -1001234567890 userbot`",
            reply_to_message_id=message.message_id,
        )
        return

    source = source_str.lower()
    repo = chat_repo or default_chat_repo
    await repo.update_ingestion_source(session, chat_id=chat_id, source=source)
    await session.commit()

    r = redis_client or get_redis_client()
    await r.set(f"tg:chat:{chat_id}:source", source)

    await safe_send_message(
        bot,
        message.chat.id,
        f"✅ 群组 `{chat_id}` 的消息导入源已切换为：`{source}`\n"
        f"（若为 `userbot`，将由 Telethon MTProto 旁路捕获包含其他机器人在内的全量发言）",
        reply_to_message_id=message.message_id,
    )


@admin_router.message(Command("stats"), SuperAdminFilter())
async def cmd_stats(
    message: Message,
    command: CommandObject,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
) -> None:
    bot = message.bot
    chat_id, _ = parse_chat_id_and_arg(command.args)

    if chat_id is None:
        await safe_send_message(
            bot,
            message.chat.id,
            "⚠️ 参数格式错误。\n使用方法：`/stats <chat_id>`\n例如：`/stats -1001234567890`",
            reply_to_message_id=message.message_id,
        )
        return

    repo = chat_repo or default_chat_repo
    stats = await repo.get_chat_stats(session, chat_id)
    chat_rec = stats.get("chat")
    msg_count = stats.get("message_count", 0)
    chunk_count = stats.get("chunk_count", 0)

    tz_str = chat_rec.timezone if chat_rec else "Asia/Shanghai"
    source = chat_rec.ingestion_source if chat_rec else "bot"
    is_active = chat_rec.is_active if chat_rec else False
    has_custom_prompt = bool(chat_rec and chat_rec.system_prompt)

    stats_text = (
        f"📊 **群组记忆统计 (`{chat_id}`)**\n\n"
        f"- **群组标题**：{chat_rec.title if chat_rec else '未知群组'}\n"
        f"- **运行状态**：{'🟢 已启用' if is_active else '🔴 未启用'}\n"
        f"- **当前时区**：`{tz_str}`\n"
        f"- **导入来源**：`{source}`\n"
        f"- **自定义人设**：{'已启用' if has_custom_prompt else '未设置 (使用默认)'}\n"
        f"- **已记忆消息总数**：`{msg_count}` 条\n"
        f"- **长期分块记忆数**：`{chunk_count}` 块"
    )
    await safe_send_message(bot, message.chat.id, stats_text, reply_to_message_id=message.message_id)


@admin_router.message(F.chat.type == "private")
async def fallback_private(message: Message) -> None:
    bot = message.bot
    text = (
        "👋 您好！我是 **Memoflow** 群聊时空记忆智能体。\n\n"
        "💡 请将我添加到群组中并在群聊中使用。\n"
        "⚠️ 私聊管理功能仅对超级管理员开放。"
    )
    await safe_send_message(bot, message.chat.id, text, reply_to_message_id=message.message_id)
