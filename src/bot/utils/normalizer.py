import json
from typing import Any

from aiogram.types import Message as TgMessage


def extract_message_payload(
    event: TgMessage,
    is_self: bool = False,
    bot_id: int | None = None,
    is_invocation: bool = False,
) -> dict[str, Any]:
    """提取 Telegram 消息并标准化为持久化字典格式，支持富媒体与转发多模态元数据提取"""
    media_type = "text"
    text = event.text or event.caption or ""
    media_meta: dict[str, Any] = {}

    if event.photo:
        media_type = "photo"
        photo = event.photo[-1]
        media_meta = {
            "file_id": photo.file_id,
            "file_unique_id": photo.file_unique_id,
            "width": photo.width,
            "height": photo.height,
        }
        text = text if text else "[图片]"
    elif event.document:
        media_type = "document"
        media_meta = {
            "file_id": event.document.file_id,
            "file_name": event.document.file_name or "",
            "file_size": event.document.file_size or 0,
            "mime_type": event.document.mime_type or "",
        }
        text = text if text else f"[文档: {event.document.file_name or '未知文件'}]"
    elif event.voice:
        media_type = "voice"
        media_meta = {
            "file_id": event.voice.file_id,
            "duration": event.voice.duration,
        }
        text = text if text else "[语音留言]"
    elif event.sticker:
        media_type = "sticker"
        media_meta = {
            "file_id": event.sticker.file_id,
            "emoji": event.sticker.emoji or "",
        }
        text = f"[贴纸: {event.sticker.emoji or ''}]"
    elif event.video:
        media_type = "video"
        media_meta = {
            "file_id": event.video.file_id,
            "duration": event.video.duration,
        }
        text = text if text else "[视频]"

    if getattr(event, "forward_origin", None):
        media_meta["forward_origin"] = str(event.forward_origin.type)

    from_user = event.from_user
    reply_to = event.reply_to_message

    return {
        "chat_id": str(event.chat.id),
        "chat_title": event.chat.title or "Telegram Group",
        "message_id": str(event.message_id),
        "user_id": str(from_user.id) if from_user else "0",
        "username": (from_user.username or "") if from_user else "",
        "full_name": (from_user.full_name or "Unknown") if from_user else "Unknown",
        "reply_to_message_id": str(reply_to.message_id) if reply_to else "",
        "text": text,
        "media_type": media_type,
        "media_meta": media_meta,
        "created_at": event.date.isoformat(),
        "is_bot": "1" if (from_user and from_user.is_bot) or is_self else "0",
        "is_self": "1" if is_self else "0",
        "is_invocation": "1" if is_invocation else "0",
        "bot_id": str(bot_id) if bot_id else "",
    }


def serialize_stream_payload(payload: dict[str, Any]) -> dict[str, str]:
    """将标准化消息字典序列化为 Redis Stream 兼容的纯字符串键值映射（纯数据处理，无网络I/O）"""
    stream_data: dict[str, str] = {}
    for k, v in payload.items():
        if isinstance(v, (dict, list)):
            stream_data[k] = json.dumps(v, ensure_ascii=False)
        elif isinstance(v, str):
            stream_data[k] = v
        else:
            stream_data[k] = str(v)
    return stream_data
