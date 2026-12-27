"""统一报告卡片渲染与 Telegram 投递管线（零点定时、/report 与超管预览共用）。"""

from __future__ import annotations

import asyncio
import logging

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup

from src.bot.utils.sender import html_to_plain_text, safe_send_message
from src.i18n import t
from src.services.report.renderer import (
    build_report_fallback_html,
    render_report_card,
)
from src.services.report.types import GroupReportData, RenderedReportCard

logger = logging.getLogger("chimey.report.delivery")

_TELEGRAM_CAPTION_LIMIT = 1024
_MAX_PHOTO_ATTEMPTS = 3
_PARSE_ERR_HINTS = ("parse", "entity", "tag", "end of", "matched", "inline url")
_PHOTO_FALLBACK_HINTS = (
    "not enough rights to send photos",
    "chat_send_photos_forbidden",
    "photo_invalid_dimensions",
    "image_process_failed",
    "caption is too long",
)


def build_report_switcher_keyboard(locale: str | None = None) -> InlineKeyboardMarkup:
    """构建群聊报告卡片下方的快捷切换按钮（日报 / 周报 / 月报，点击新发当前周期卡片）。"""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=t("report.btn.daily", locale), callback_data="rpt:gen:daily"
                ),
                InlineKeyboardButton(
                    text=t("report.btn.weekly", locale), callback_data="rpt:gen:weekly"
                ),
                InlineKeyboardButton(
                    text=t("report.btn.monthly", locale), callback_data="rpt:gen:monthly"
                ),
            ]
        ]
    )


async def resolve_chat_username_safe(bot: Bot, chat_id: int) -> str | None:
    """尽力探测群公开 username 以生成公开深链；失败时回退私有超级群深链格式。"""
    try:
        tg_chat = await bot.get_chat(chat_id)
        username = getattr(tg_chat, "username", None)
        return str(username) if isinstance(username, str) and username.strip() else None
    except Exception:
        return None


def _prepare_caption(caption_html: str) -> tuple[str, str | None]:
    """若 HTML 配文仍超出 Telegram 1024 上限，直接转为纯文本截断避免腰斩 HTML 标签。"""
    if len(caption_html) <= _TELEGRAM_CAPTION_LIMIT:
        return caption_html, "HTML"
    plain = html_to_plain_text(caption_html)
    return plain[: _TELEGRAM_CAPTION_LIMIT - 1].rstrip() + "…", None


async def _send_photo_with_fallback(
    bot: Bot,
    target_chat_id: int,
    card: RenderedReportCard,
    *,
    reply_to_message_id: int | None = None,
    disable_notification: bool = False,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> bool:
    """发送 PNG 卡片；遇 reply 失效/HTML 解析异常分步降级；遇禁发图权限返回 False 交由文本兜底。"""
    caption, pm = _prepare_caption(card.caption_html)
    rid = reply_to_message_id

    for attempt in range(_MAX_PHOTO_ATTEMPTS):
        photo_kwargs: dict[str, object] = {
            "chat_id": target_chat_id,
            "photo": BufferedInputFile(card.png_bytes, filename=card.filename),
            "caption": caption,
            "parse_mode": pm,
            "reply_to_message_id": rid,
            "disable_notification": disable_notification,
        }
        if reply_markup is not None:
            photo_kwargs["reply_markup"] = reply_markup
        try:
            await bot.send_photo(**photo_kwargs)
            return True
        except TelegramBadRequest as exc:
            err = str(exc).lower()
            if any(hint in err for hint in _PHOTO_FALLBACK_HINTS):
                logger.warning(
                    "[report.delivery] 发图受限/异常，降级纯文本发送 (chat=%s): %s",
                    target_chat_id,
                    exc,
                )
                return False
            if attempt == _MAX_PHOTO_ATTEMPTS - 1:
                raise
            if rid is not None and "replied" in err and "not found" in err:
                rid = None
                logger.warning("[report.delivery] 回复目标已删，去掉 reply 重试 (chat=%s)", target_chat_id)
            elif pm is not None and any(k in err for k in _PARSE_ERR_HINTS):
                caption = html_to_plain_text(card.caption_html)[:_TELEGRAM_CAPTION_LIMIT]
                pm = None
                logger.warning("[report.delivery] 配文 HTML 解析异常，降级纯文本配文 (chat=%s): %s", target_chat_id, exc)
            else:
                raise
    return False


async def send_report_card(
    bot: Bot,
    target_chat_id: int,
    data: GroupReportData,
    *,
    chat_username: str | None = None,
    reply_to_message_id: int | None = None,
    disable_notification: bool = False,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> bool:
    """在工作线程渲染 PNG 卡片并发送至目标会话；渲染异常或群禁发图时自动降级原生 HTML 文本。"""
    try:
        card = await asyncio.to_thread(render_report_card, data, chat_username=chat_username)
    except Exception as exc:
        logger.error(
            "[report.delivery] 渲染 PNG 卡片失败，降级文本发送 (chat=%s): %s",
            data.chat_id,
            exc,
            exc_info=True,
        )
        fallback = build_report_fallback_html(data, chat_username=chat_username)
        await safe_send_message(
            bot,
            target_chat_id,
            fallback,
            reply_to_message_id=reply_to_message_id,
            parse_mode="HTML",
            is_html=True,
            disable_notification=disable_notification,
            reply_markup=reply_markup,
        )
        return True

    sent_photo = await _send_photo_with_fallback(
        bot,
        target_chat_id,
        card,
        reply_to_message_id=reply_to_message_id,
        disable_notification=disable_notification,
        reply_markup=reply_markup,
    )
    if not sent_photo:
        await safe_send_message(
            bot,
            target_chat_id,
            card.fallback_html,
            reply_to_message_id=reply_to_message_id,
            parse_mode="HTML",
            is_html=True,
            disable_notification=disable_notification,
            reply_markup=reply_markup,
        )
    return True
