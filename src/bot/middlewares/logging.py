import logging
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from typing import Any

from aiogram import BaseMiddleware
from aiogram.types import Update

logger = logging.getLogger(__name__)

# 保存最近处理的 Update，以 update_id 为 key（解决 aiogram 在中间件退出后才记录日志的时序问题）
_recent_updates: OrderedDict[int, Update] = OrderedDict()
_MAX_CACHE_SIZE = 1000

# 协程上下文兜底
current_update_ctx: ContextVar[Update | None] = ContextVar("current_update_ctx", default=None)


def extract_update_info(update: Update) -> str:
    """从 Telegram Update 中提取事件类型、chat_id、user_id 以及可读描述信息"""
    event = getattr(update, update.event_type, None)
    if not event:
        return f"type={update.event_type}"

    # 尝试解析 chat 属性
    chat = getattr(event, "chat", None)
    if not chat and hasattr(event, "message") and event.message:
        chat = getattr(event.message, "chat", None)

    # 尝试解析 user 属性（from_user 或 user）
    user = getattr(event, "from_user", None) or getattr(event, "user", None)

    parts: list[str] = [f"type={update.event_type}"]

    if chat:
        chat_desc = f"chat={chat.id}"
        title = getattr(chat, "title", None) or getattr(chat, "username", None)
        if title:
            chat_desc += f"({title})"
        parts.append(chat_desc)

    if user:
        user_desc = f"user={user.id}"
        if getattr(user, "username", None):
            user_desc += f"(@{user.username})"
        elif getattr(user, "full_name", None):
            user_desc += f"({user.full_name})"
        parts.append(user_desc)

    # 如果是文本类消息，追加简短预览（截取前 20 字符），方便实时排查；
    # 私聊跳过预览：超管可能在私聊发送 API Key 等敏感内容，预览会落进持久化日志
    chat_type = getattr(chat, "type", None) if chat else None
    if chat_type != "private":
        text = getattr(event, "text", None) or getattr(event, "caption", None)
        if text:
            clean_text = text.replace("\n", " ").strip()
            preview = clean_text[:20] + "..." if len(clean_text) > 20 else clean_text
            parts.append(f'text="{preview}"')

    return ", ".join(parts)


class AiogramEventLogFilter(logging.Filter):
    """日志过滤器：拦截 aiogram.event 的默认日志并自动丰富附加信息（chat_id, user_id 等）"""

    def filter(self, record: logging.LogRecord) -> bool:
        # aiogram 默认格式：Update id=%s is %s. Duration %d ms by bot id=%d
        if (
            record.name == "aiogram.event"
            and isinstance(record.args, tuple)
            and len(record.args) >= 4
        ):
            upd_id: int | None = None
            try:
                upd_id = int(record.args[0])
            except (ValueError, TypeError):
                pass

            update: Update | None = None
            if upd_id is not None:
                update = _recent_updates.pop(upd_id, None)

            if update is None:
                update = current_update_ctx.get()

            if update:
                extra_info = extract_update_info(update)
                update_id, status, duration, bot_id = record.args[:4]
                record.msg = "Update id=%s [%s] is %s. Duration %d ms by bot id=%d"
                record.args = (update_id, extra_info, status, duration, bot_id)
        return True


class UpdateLoggingMiddleware(BaseMiddleware):
    """全局 Update 日志增强中间件：捕获当前处理的 Update，向全局日志过滤器提供上下文"""

    async def __call__(
        self,
        handler: Callable[[Update, dict[str, Any]], Awaitable[Any]],
        event: Update,
        data: dict[str, Any],
    ) -> Any:
        # 存入短期缓存，供外层 finally 里的 loggers.event.info 消费
        _recent_updates[event.update_id] = event
        if len(_recent_updates) > _MAX_CACHE_SIZE:
            _recent_updates.popitem(last=False)

        token = current_update_ctx.set(event)
        try:
            return await handler(event, data)
        finally:
            current_update_ctx.reset(token)


_filter_installed = False


def setup_event_logger() -> None:
    """初始化 aiogram.event 日志增强拦截器"""
    global _filter_installed
    if not _filter_installed:
        event_filter = AiogramEventLogFilter()
        aiogram_event_logger = logging.getLogger("aiogram.event")
        aiogram_event_logger.addFilter(event_filter)
        _filter_installed = True
