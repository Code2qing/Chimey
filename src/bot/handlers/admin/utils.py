"""管理员面板通用小工具（回调解析、安全 HTML 面板渲染与纯文本降级、通用分页）。"""

import html
import re
from collections.abc import Sequence
from typing import Any

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

from src.bot.utils.sender import _is_reply_target_missing, markdown_to_telegram_html
from src.db.repositories import ChatRepository
from src.db.session import SessionFactory
from src.i18n import resolve_admin_locale, t

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_MAX_PANEL_SEND_ATTEMPTS = 3


def _parse_cb_int(data: str | None, index: int) -> int | None:
    """从以 `:` 分隔的回调数据中解析指定段索引的整数。"""
    if not data:
        return None
    parts = data.split(":")
    if len(parts) <= index:
        return None
    try:
        return int(parts[index])
    except ValueError:
        return None


def _parse_cb_chat_id(data: str | None, index: int = 2) -> int | None:
    """从 `adm:xxx:{chat_id}...` 回调数据中解析群组 ID。"""
    return _parse_cb_int(data, index)


def _parse_cb_entity_id(data: str | None) -> int | None:
    """解析回调 data 第 3 段中的整数主键 ID。"""
    return _parse_cb_int(data, 2)


def _html_to_plain_fallback(html_text: str) -> str:
    """将 HTML 文本清洗为可读纯文本，供 Telegram HTML 解析报错时兜底降级。"""
    return html.unescape(_HTML_TAG_RE.sub("", html_text))


async def _send_panel_message(
    bot: Any,
    chat_id: int,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    *,
    is_html: bool = False,
    reply_to_message_id: int | None = None,
) -> Any:
    """发送面板消息（HTML 渲染，遇实体/URL 解析报错或被回复消息已删时自动降级）。"""
    html_text = text if is_html else markdown_to_telegram_html(text)
    text_to_send = html_text
    pm: str | None = "HTML"
    rid = reply_to_message_id

    for attempt in range(_MAX_PANEL_SEND_ATTEMPTS):
        kwargs: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text_to_send,
            "parse_mode": pm,
            "reply_markup": reply_markup,
        }
        if rid is not None:
            kwargs["reply_to_message_id"] = rid
        try:
            return await bot.send_message(**kwargs)
        except TelegramBadRequest as exc:
            if attempt == _MAX_PANEL_SEND_ATTEMPTS - 1:
                raise
            err_str = str(exc).lower()
            if rid is not None and _is_reply_target_missing(err_str):
                rid = None
            elif pm is not None:
                text_to_send = _html_to_plain_fallback(html_text)
                pm = None
            else:
                raise


async def _edit_panel(
    callback: CallbackQuery,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    *,
    is_html: bool = False,
) -> None:
    """在回调来源消息上原地刷新面板文本（支持受控 HTML 与纯文本兜底降级）。

    - 内容无变化时（Telegram 报 "message is not modified"）直接返回；
    - HTML 解析类报错时尝试以纯文本原地编辑，避免面板卡死或重复发消息；
    - 若回调已无附带消息（如消息被删）或其他编辑异常，则降级为发送新消息（同样带纯文本兜底）。
    """
    html_text = text if is_html else markdown_to_telegram_html(text)
    if callback.message:
        try:
            await callback.message.edit_text(
                html_text, parse_mode="HTML", reply_markup=reply_markup
            )
            return
        except TelegramBadRequest as e:
            low = str(e).lower()
            if "message is not modified" in low:
                return
            if "can't parse entities" in low or "inline url is invalid" in low:
                try:
                    await callback.message.edit_text(
                        _html_to_plain_fallback(html_text),
                        parse_mode=None,
                        reply_markup=reply_markup,
                    )
                    return
                except Exception:
                    pass
        except Exception:
            pass
    await _send_panel_message(
        callback.bot,
        callback.from_user.id,
        html_text,
        reply_markup=reply_markup,
        is_html=True,
    )


def _build_confirm_keyboard(
    confirm_text: str,
    confirm_cb: str,
    cancel_cb: str,
    *,
    locale: str | None = None,
) -> InlineKeyboardMarkup:
    """构造通用二次确认内联键盘。"""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=confirm_text, callback_data=confirm_cb),
                InlineKeyboardButton(
                    text=t("common.btn.cancel_back", locale), callback_data=cancel_cb
                ),
            ]
        ]
    )


async def _get_chat_or_alert(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    chat_id: int,
    repo: ChatRepository,
    *,
    locale: str | None = None,
):
    """短只读事务获取群组记录；不存在时在连接释放后弹提示并返回 None。"""
    async with session_factory() as session:
        chat = await repo.get_chat(session, chat_id)
    if not chat:
        eff_locale = locale or resolve_admin_locale(callback)
        await callback.answer(
            t("common.alert.chat_not_found", eff_locale, chat_id=chat_id), show_alert=True
        )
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
    cur_page: int,
    total_pages: int,
    cb_prefix: str,
    *,
    noop_cb: str = "adm:noop",
    locale: str | None = None,
) -> list[InlineKeyboardButton]:
    """构建通用分页导航行；仅 1 页时返回空列表。"""
    if total_pages <= 1:
        return []
    row: list[InlineKeyboardButton] = []
    if cur_page > 0:
        row.append(
            InlineKeyboardButton(
                text=t("common.btn.prev_page", locale),
                callback_data=f"{cb_prefix}:{cur_page - 1}",
            )
        )
    row.append(
        InlineKeyboardButton(text=f"{cur_page + 1} / {total_pages}", callback_data=noop_cb)
    )
    if cur_page + 1 < total_pages:
        row.append(
            InlineKeyboardButton(
                text=t("common.btn.next_page", locale),
                callback_data=f"{cb_prefix}:{cur_page + 1}",
            )
        )
    return row
