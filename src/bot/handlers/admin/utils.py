"""管理员面板通用小工具。"""

import asyncio

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, InlineKeyboardMarkup
from sqlalchemy.ext.asyncio import AsyncSession

from src.bot.utils.sender import markdown_to_telegram_html
from src.db.repositories import ChatRepository


async def _keep_typing_alive(bot, chat_id: int) -> None:
    """每 4 秒向 Telegram 发送一次 typing 状态以维持客户端界面的输入状态动画"""
    try:
        while True:
            await bot.send_chat_action(chat_id=chat_id, action="typing")
            await asyncio.sleep(4.0)
    except asyncio.CancelledError:
        pass


def _parse_cb_chat_id(data: str, index: int = 2) -> int | None:
    """从 `adm:xxx:{chat_id}...` 回调数据中解析群组 ID"""
    try:
        return int(data.split(":")[index])
    except (ValueError, IndexError):
        return None


async def _edit_panel(
    callback: CallbackQuery,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    """在回调来源消息上原地刷新面板文本（Markdown 转 HTML）。

    - 内容无变化时（Telegram 报 "message is not modified"）直接返回，
      避免降级分支重复发送一条新面板。
    - 若回调已无附带消息（如消息被删）或编辑失败，则降级为发送一条新消息。
    """
    html_text = markdown_to_telegram_html(text)
    if callback.message:
        try:
            await callback.message.edit_text(
                html_text, parse_mode="HTML", reply_markup=reply_markup
            )
            return
        except TelegramBadRequest as e:
            if "message is not modified" in str(e).lower():
                return
        except Exception:
            pass
    await callback.bot.send_message(
        chat_id=callback.from_user.id,
        text=html_text,
        parse_mode="HTML",
        reply_markup=reply_markup,
    )


async def _get_chat_or_alert(
    callback: CallbackQuery,
    session: AsyncSession,
    chat_id: int,
    repo: ChatRepository,
):
    """获取群组记录；不存在时弹提示并返回 None"""
    chat = await repo.get_chat(session, chat_id)
    if not chat:
        await callback.answer(f"未找到群组 {chat_id} 的记录", show_alert=True)
        return None
    return chat
