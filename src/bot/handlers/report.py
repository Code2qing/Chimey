"""群聊内 /report 命令：零成本即时生成并发送群聊日报 / 周报 / 月报卡片。"""

from __future__ import annotations

import re

import redis.asyncio as aioredis
from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Filter
from aiogram.types import CallbackQuery, Message

from src.bot.manager import bot_manager
from src.bot.utils.chat_status import get_or_elect_chat_bot, is_chat_active
from src.bot.utils.sender import html_to_plain_text, safe_send_message
from src.db.redis import get_redis_client
from src.db.repositories import ChatRepository
from src.db.repositories import chat_repo as default_chat_repo
from src.db.session import SessionFactory
from src.i18n import extract_telegram_language_code, resolve_chat_locale, t
from src.services.report.aggregator import ReportAggregatorService, report_aggregator
from src.services.report.constants import (
    REPORT_CMD_COOLDOWN_SECONDS,
    REPORT_TYPE_DAILY,
    REPORT_TYPE_MONTHLY,
    REPORT_TYPE_WEEKLY,
    SCHEDULED_REPORT_TYPES,
)
from src.services.report.delivery import build_report_switcher_keyboard, send_report_card

report_router = Router(name="report_router")

_REPORT_CMD_RE = re.compile(r"^/report(?:@([A-Za-z0-9_]+))?(?:\s+(.*))?$", re.IGNORECASE)

_ARG_ALIAS_MAP: dict[str, str] = {
    "": REPORT_TYPE_DAILY,
    "daily": REPORT_TYPE_DAILY,
    "weekly": REPORT_TYPE_WEEKLY,
    "monthly": REPORT_TYPE_MONTHLY,
}


def parse_report_type_arg(raw_arg: str) -> str | None:
    """将 /report 后置参数归一化为报告类型（仅支持无参数 / daily / weekly / monthly，拒绝多余参数）。"""
    token = (raw_arg or "").strip().lower()
    return _ARG_ALIAS_MAP.get(token)


class ReportCommandFilter(Filter):
    """匹配已激活群组中的 /report 命令（裸命令由负责 Bot 独占响应）。"""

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
        match = _REPORT_CMD_RE.match((message.text or "").strip())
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


async def _acquire_cmd_cooldown(r: aioredis.Redis, chat_id: int) -> bool:
    key = f"tg:report:cmd_cd:{chat_id}"
    try:
        return bool(await r.set(key, "1", ex=REPORT_CMD_COOLDOWN_SECONDS, nx=True))
    except Exception:
        return True


async def _release_cmd_cooldown(r: aioredis.Redis, chat_id: int) -> None:
    try:
        await r.delete(f"tg:report:cmd_cd:{chat_id}")
    except Exception:
        pass


async def _safe_callback_answer(
    callback: CallbackQuery, text: str | None = None, *, show_alert: bool = False
) -> None:
    try:
        await callback.answer(text, show_alert=show_alert)
    except TelegramBadRequest:
        pass


@report_router.message(ReportCommandFilter())
async def cmd_group_report(
    message: Message,
    bot: Bot,
    session_factory: SessionFactory,
    redis_client: aioredis.Redis | None = None,
    chat_repo: ChatRepository = default_chat_repo,
    aggregator: ReportAggregatorService = report_aggregator,
) -> None:
    """群内执行 /report [daily|weekly|monthly] 即时发送当前周期报告卡片。"""
    async with session_factory() as session:
        chat = await chat_repo.get_chat(session, message.chat.id)
    raw_lang = getattr(chat, "language", None) if chat else None
    locale = resolve_chat_locale(
        raw_lang if isinstance(raw_lang, str) else None,
        client_language_code=extract_telegram_language_code(message),
    )

    match = _REPORT_CMD_RE.match((message.text or "").strip())
    raw_arg = (match.group(2) or "").strip() if match else ""
    report_type = parse_report_type_arg(raw_arg)
    if report_type is None:
        await safe_send_message(
            bot,
            message.chat.id,
            t("report.cmd.usage", locale),
            reply_to_message_id=message.message_id,
            parse_mode="HTML",
            is_html=True,
            reply_markup=build_report_switcher_keyboard(locale),
        )
        return

    r = redis_client or get_redis_client()
    if not await _acquire_cmd_cooldown(r, message.chat.id):
        await safe_send_message(
            bot,
            message.chat.id,
            t("report.cmd.cooldown", locale, seconds=REPORT_CMD_COOLDOWN_SECONDS),
            reply_to_message_id=message.message_id,
            parse_mode=None,
        )
        return

    try:
        data = await aggregator.build_report(
            session_factory,
            chat_id=message.chat.id,
            report_type=report_type,
            current_period=True,
            locale_override=locale,
        )
    except Exception:
        await _release_cmd_cooldown(r, message.chat.id)
        raise

    switcher_kb = build_report_switcher_keyboard(locale)
    if data is None or data.total_messages == 0:
        # 空周期不锁群 30s，方便群友立即改点周报/月报按钮
        await _release_cmd_cooldown(r, message.chat.id)
        await safe_send_message(
            bot,
            message.chat.id,
            t(
                "report.cmd.empty",
                locale,
                report_name=t(f"report.name.{report_type}", locale),
                date_range=data.period.date_range_label if data else "-",
            ),
            reply_to_message_id=message.message_id,
            parse_mode="HTML",
            is_html=True,
            reply_markup=switcher_kb,
        )
        return

    await send_report_card(
        bot,
        message.chat.id,
        data,
        chat_username=getattr(message.chat, "username", None),
        reply_to_message_id=message.message_id,
        disable_notification=False,
        reply_markup=switcher_kb,
    )


@report_router.callback_query(
    F.data.startswith("rpt:gen:"),
    F.message.chat.type.in_({"group", "supergroup"}),
)
async def cb_group_report_switch(
    callback: CallbackQuery,
    bot: Bot,
    session_factory: SessionFactory,
    redis_client: aioredis.Redis | None = None,
    chat_repo: ChatRepository = default_chat_repo,
    aggregator: ReportAggregatorService = report_aggregator,
) -> None:
    """点击群聊报告卡片下方按钮，新发对应周期的当前实时报告卡片。"""
    if not callback.from_user or callback.from_user.is_bot or not callback.message:
        await _safe_callback_answer(callback)
        return

    chat_id = callback.message.chat.id
    parts = (callback.data or "").split(":")
    report_type = parts[2] if len(parts) == 3 else ""
    if report_type not in SCHEDULED_REPORT_TYPES:
        await _safe_callback_answer(callback)
        return

    r = redis_client or get_redis_client()
    if not await is_chat_active(r, chat_id, session_factory=session_factory):
        await _safe_callback_answer(callback)
        return
    if not bot_manager.is_bot_active(bot.id):
        await _safe_callback_answer(callback)
        return
    assigned = await get_or_elect_chat_bot(
        r,
        chat_id,
        bot.id,
        session_factory=session_factory,
        title=getattr(callback.message.chat, "title", None) or "Telegram Group",
        is_active_fn=bot_manager.is_bot_active,
    )
    if assigned != bot.id:
        await _safe_callback_answer(callback)
        return

    async with session_factory() as session:
        chat = await chat_repo.get_chat(session, chat_id)
    raw_lang = getattr(chat, "language", None) if chat else None
    locale = resolve_chat_locale(
        raw_lang if isinstance(raw_lang, str) else None,
        client_language_code=extract_telegram_language_code(callback),
    )

    if not await _acquire_cmd_cooldown(r, chat_id):
        await _safe_callback_answer(
            callback,
            t("report.cmd.cooldown", locale, seconds=REPORT_CMD_COOLDOWN_SECONDS),
            show_alert=True,
        )
        return

    # 聚合后应答以便空周期直接弹窗提示；异常时务必释放冷却并结束 spinner
    try:
        data = await aggregator.build_report(
            session_factory,
            chat_id=chat_id,
            report_type=report_type,
            current_period=True,
            locale_override=locale,
        )
    except Exception:
        await _release_cmd_cooldown(r, chat_id)
        await _safe_callback_answer(callback)
        raise

    if data is None or data.total_messages == 0:
        await _release_cmd_cooldown(r, chat_id)
        empty_html = t(
            "report.cmd.empty",
            locale,
            report_name=t(f"report.name.{report_type}", locale),
            date_range=data.period.date_range_label if data else "-",
        )
        await _safe_callback_answer(
            callback,
            html_to_plain_text(empty_html)[:200],
            show_alert=True,
        )
        return

    await _safe_callback_answer(callback)
    await send_report_card(
        bot,
        chat_id,
        data,
        chat_username=getattr(callback.message.chat, "username", None),
        disable_notification=False,
        reply_markup=build_report_switcher_keyboard(locale),
    )
