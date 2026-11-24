"""机器人被呼叫判定工具（从 src.bot.filters.invocation 迁移而来）。

放在 utils 而非 filters：这是纯判定逻辑，被 filters 与 middlewares 平级引用；
filters 本就依赖 utils，不会产生循环引用。
"""

import re
from collections.abc import Iterable

from aiogram import Bot
from aiogram.types import ForumTopicCreated, Message

from src.bot.manager import resolve_bot_identity


def _is_group_human_message(message: Message) -> bool:
    if not message or not message.from_user or message.from_user.is_bot:
        return False
    return message.chat.type in ("group", "supergroup")


def _is_reply_to_bot_ids(message: Message, target_bot_ids: set[int]) -> bool:
    """判断消息是否回复了目标机器人集合中的任一成员（排除 Forum Topic 创建服务消息）。"""
    reply_to = message.reply_to_message
    if not reply_to or not target_bot_ids:
        return False
    if isinstance(getattr(reply_to, "forum_topic_created", None), ForumTopicCreated):
        return False
    reply_user = getattr(reply_to, "from_user", None)
    return bool(reply_user and reply_user.id in target_bot_ids)


def _matches_ask_target(raw_text: str, clean_username: str) -> bool:
    return bool(
        clean_username
        and re.match(
            rf"^/ask@{re.escape(clean_username)}(?:\s+|$)",
            raw_text,
            flags=re.IGNORECASE,
        )
    )


def _contains_username_mention(raw_text: str, clean_username: str) -> bool:
    return bool(
        clean_username
        and re.search(
            rf"(?<![A-Za-z0-9_])@{re.escape(clean_username)}(?![A-Za-z0-9_])",
            raw_text,
            flags=re.IGNORECASE,
        )
    )


def is_explicitly_invoked_for_any(
    message: Message,
    bot_ids: Iterable[int] = (),
    bot_usernames: Iterable[str] = (),
) -> bool:
    """判断消息是否显式呼叫目标机器人集合中的任一机器人（@机器人、/ask@bot 或回复该机器人）。"""
    if not _is_group_human_message(message):
        return False

    target_ids = {
        bid for bid in bot_ids if isinstance(bid, int) and not isinstance(bid, bool)
    }
    target_usernames = {
        u.strip().lstrip("@").lower() for u in bot_usernames if isinstance(u, str) and u.strip()
    }

    # 1. 回复了目标集合中任一机器人的发言
    if _is_reply_to_bot_ids(message, target_ids):
        return True

    raw_text = (message.text or message.caption or "").strip()

    # 2. 显式带有 @bot_username 的 /ask 命令
    if any(_matches_ask_target(raw_text, uname) for uname in target_usernames):
        return True

    # 3. 文本或实体中包含 @bot_username（严格用户名边界，避免 @bot 误匹配 @bot_2）
    if any(_contains_username_mention(raw_text, uname) for uname in target_usernames):
        return True

    for entity in message.entities or message.caption_entities or []:
        if entity.type == "text_mention" and entity.user and entity.user.id in target_ids:
            return True

    return False


def is_explicitly_invoked(message: Message, bot_id: int, bot_username: str) -> bool:
    """判断消息是否明确指定呼叫当前机器人（@机器人、/ask@bot_username 或 回复该机器人的消息）"""
    return is_explicitly_invoked_for_any(
        message,
        bot_ids=(bot_id,),
        bot_usernames=(bot_username,) if bot_username else (),
    )


def is_bare_ask_command(message: Message) -> bool:
    """检查是否为未携带任何 @ 目标后缀的纯 /ask 斜杠命令"""
    if not _is_group_human_message(message):
        return False
    raw_text = (message.text or message.caption or "").strip()
    return bool(re.match(r"^/ask(?:\s+|$)", raw_text, flags=re.IGNORECASE))


def is_any_bot_invoked(
    message: Message,
    bot_ids: Iterable[int] = (),
    bot_usernames: Iterable[str] = (),
    *,
    is_assigned_bot: bool = True,
) -> bool:
    """判断消息是否在呼叫目标集合中的任一机器人（或裸 /ask 命令）。"""
    if is_explicitly_invoked_for_any(message, bot_ids=bot_ids, bot_usernames=bot_usernames):
        return True
    if is_assigned_bot and is_bare_ask_command(message):
        return True
    return False


def is_bot_invoked_by_identity(
    message: Message, bot_id: int, bot_username: str, is_assigned_bot: bool = True
) -> bool:
    """判断消息是否在呼叫机器人（显式呼叫直接放行，纯 /ask 仅负责该群的主服务 Bot 放行）"""
    if is_explicitly_invoked(message, bot_id, bot_username):
        return True
    if is_assigned_bot and is_bare_ask_command(message):
        return True
    return False


async def is_bot_invoked(message: Message, bot: Bot, is_assigned_bot: bool = True) -> bool:
    """判断消息是否在呼叫机器人（与群组激活状态无关）。"""
    bot_id, bot_username = await resolve_bot_identity(bot)
    return is_bot_invoked_by_identity(
        message, bot_id, bot_username, is_assigned_bot=is_assigned_bot
    )
