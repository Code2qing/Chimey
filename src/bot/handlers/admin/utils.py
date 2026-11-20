"""管理员面板通用小工具。"""

from collections.abc import Sequence
from typing import Any

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

from src.bot.utils.sender import markdown_to_telegram_html
from src.db.repositories import ChatRepository
from src.db.session import SessionFactory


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


def _parse_cb_entity_id(data: str | None) -> int | None:
    """解析回调 data 第 3 段中的整数主键 ID"""
    if not data:
        return None
    parts = data.split(":")
    if len(parts) < 3:
        return None
    try:
        return int(parts[2])
    except ValueError:
        return None


def _build_confirm_keyboard(
    confirm_text: str, confirm_cb: str, cancel_cb: str
) -> InlineKeyboardMarkup:
    """构造通用二次确认内联键盘"""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=confirm_text, callback_data=confirm_cb),
                InlineKeyboardButton(text="🔙 取消返回", callback_data=cancel_cb),
            ]
        ]
    )


async def _get_chat_or_alert(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    chat_id: int,
    repo: ChatRepository,
):
    """短只读事务获取群组记录；不存在时在连接释放后弹提示并返回 None"""
    async with session_factory() as session:
        chat = await repo.get_chat(session, chat_id)
    if not chat:
        await callback.answer(f"未找到群组 {chat_id} 的记录", show_alert=True)
        return None
    return chat


def _grid_buttons(
    buttons: Sequence[InlineKeyboardButton], cols: int = 2
) -> list[list[InlineKeyboardButton]]:
    """将扁平按钮列表按每行 cols 个切分为二维键盘行。"""
    return [list(buttons[i : i + cols]) for i in range(0, len(buttons), cols)]


def _paginate_items(
    items: Sequence[Any], page: int, page_size: int
) -> tuple[list[Any], int, int]:
    """按页码切片序列，返回 (当前页条目, 修正后页码, 总页数)。"""
    total_pages = max(1, (len(items) + page_size - 1) // page_size)
    cur_page = max(0, min(page, total_pages - 1))
    start = cur_page * page_size
    return list(items[start : start + page_size]), cur_page, total_pages


def _build_pagination_row(
    cur_page: int, total_pages: int, cb_prefix: str
) -> list[InlineKeyboardButton]:
    """构建通用分页导航行；仅 1 页时返回空列表。"""
    if total_pages <= 1:
        return []
    row: list[InlineKeyboardButton] = []
    if cur_page > 0:
        row.append(
            InlineKeyboardButton(text="⬅️ 上一页", callback_data=f"{cb_prefix}:{cur_page - 1}")
        )
    row.append(
        InlineKeyboardButton(text=f"{cur_page + 1} / {total_pages}", callback_data="adm:noop")
    )
    if cur_page + 1 < total_pages:
        row.append(
            InlineKeyboardButton(text="➡️ 下一页", callback_data=f"{cb_prefix}:{cur_page + 1}")
        )
    return row
