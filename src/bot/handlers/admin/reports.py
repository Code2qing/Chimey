"""超管控制台：单群定时报告卡片（日报/周报/月报）配置回调、阈值输入与私聊预览处理器。"""

from __future__ import annotations

import html

from aiogram import F
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from src.bot.filters.admin import SuperAdminFilter
from src.bot.handlers.admin import admin_router
from src.bot.handlers.admin.report_keyboards import (
    build_admin_report_keyboard,
    render_admin_report_text,
)
from src.bot.handlers.admin.utils import (
    _edit_panel,
    _get_chat_or_alert,
    _parse_cb_chat_id,
    _send_panel_message,
)
from src.bot.manager import bot_manager
from src.bot.states import AdminReportInputState
from src.db.report_models import MAX_REPORT_MIN_MESSAGES, MIN_REPORT_MIN_MESSAGES
from src.db.repositories import ChatRepository, ReportRepository
from src.db.repositories import chat_repo as default_chat_repo
from src.db.repositories import report_repo as default_report_repo
from src.db.session import SessionFactory
from src.i18n import resolve_admin_locale, t
from src.services.report.aggregator import ReportAggregatorService, report_aggregator
from src.services.report.constants import SCHEDULED_REPORT_TYPES
from src.services.report.delivery import resolve_chat_username_safe, send_report_card

_TOGGLE_FIELD_MAP: dict[str, str] = {
    "daily": "daily_enabled",
    "weekly": "weekly_enabled",
    "monthly": "monthly_enabled",
}


def _parse_report_action_cb(data: str | None) -> tuple[int | None, str | None]:
    parts = (data or "").split(":")
    if len(parts) != 4 or parts[3] not in SCHEDULED_REPORT_TYPES:
        return None, None
    chat_id = _parse_cb_chat_id(f"adm:rpt:{parts[2]}")
    return (chat_id, parts[3]) if chat_id is not None else (None, None)


async def _refresh_report_panel(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    chat_id: int,
    c_repo: ChatRepository,
    r_repo: ReportRepository,
    *,
    prefix: str = "",
    locale: str | None = None,
) -> bool:
    eff_locale = locale or resolve_admin_locale(callback)
    chat = await _get_chat_or_alert(callback, session_factory, chat_id, c_repo, locale=eff_locale)
    if not chat:
        return False
    async with session_factory() as session:
        cfg = await r_repo.get_config(session, chat_id)
    text = render_admin_report_text(chat, cfg, locale=eff_locale)
    if prefix:
        text = f"{prefix}\n\n{text}"
    kb = build_admin_report_keyboard(chat_id, cfg, locale=eff_locale)
    await _edit_panel(callback, text, kb, is_html=True)
    return True


@admin_router.callback_query(F.data.startswith("adm:rpt:"), SuperAdminFilter())
async def cb_admin_report_menu(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    r_repo: ReportRepository = default_report_repo,
) -> None:
    await state.clear()
    locale = resolve_admin_locale(callback)
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer(t("adm.err.invalid_param", locale), show_alert=True)
        return
    if await _refresh_report_panel(
        callback, session_factory, chat_id, chat_repo, r_repo, locale=locale
    ):
        await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:rpt_tg:"), SuperAdminFilter())
async def cb_admin_report_toggle(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    r_repo: ReportRepository = default_report_repo,
) -> None:
    await state.clear()
    locale = resolve_admin_locale(callback)
    chat_id, report_type = _parse_report_action_cb(callback.data)
    if chat_id is None or report_type is None:
        await callback.answer(t("adm.err.invalid_param", locale), show_alert=True)
        return
    chat = await _get_chat_or_alert(callback, session_factory, chat_id, chat_repo, locale=locale)
    if not chat:
        return

    field = _TOGGLE_FIELD_MAP[report_type]
    async with session_factory.begin() as session:
        cur = await r_repo.get_config(session, chat_id)
        new_val = not bool(getattr(cur, field, False))
        await r_repo.upsert_config(session, chat_id, **{field: new_val})

    name = t(f"report.name.{report_type}", locale)
    state_label = t("common.status.on" if new_val else "common.status.off", locale)
    toast = t("adm.rpt.toast.toggled", locale, name=name, state=state_label)
    if await _refresh_report_panel(
        callback,
        session_factory,
        chat_id,
        chat_repo,
        r_repo,
        prefix=f"✅ {html.escape(toast)}",
        locale=locale,
    ):
        await callback.answer(toast)


@admin_router.callback_query(F.data.startswith("adm:rpt_min:"), SuperAdminFilter())
async def cb_admin_report_min_prompt(
    callback: CallbackQuery,
    state: FSMContext,
) -> None:
    locale = resolve_admin_locale(callback)
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer(t("adm.err.invalid_param", locale), show_alert=True)
        return
    await state.clear()
    await state.set_state(AdminReportInputState.waiting_min_messages)
    await state.update_data(panel_chat_id=chat_id)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=t("common.btn.cancel_back", locale),
                    callback_data=f"adm:rpt:{chat_id}",
                )
            ]
        ]
    )
    await _edit_panel(
        callback,
        t(
            "adm.rpt.input.min_msgs",
            locale,
            min_val=MIN_REPORT_MIN_MESSAGES,
            max_val=MAX_REPORT_MIN_MESSAGES,
        ),
        kb,
        is_html=True,
    )
    await callback.answer()


@admin_router.message(
    AdminReportInputState.waiting_min_messages,
    SuperAdminFilter(),
    F.chat.type == "private",
    F.text,
)
async def handle_admin_report_min_input(
    message: Message,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    r_repo: ReportRepository = default_report_repo,
) -> None:
    locale = resolve_admin_locale(message)
    state_data = await state.get_data()
    chat_id = state_data.get("panel_chat_id")
    if not isinstance(chat_id, int):
        await state.clear()
        await _send_panel_message(message.bot, message.chat.id, t("adm.err.state_expired", locale))
        return

    raw = (message.text or "").strip()
    try:
        val = int(raw)
        if not (MIN_REPORT_MIN_MESSAGES <= val <= MAX_REPORT_MIN_MESSAGES):
            raise ValueError
    except ValueError:
        err = t(
            "adm.rpt.err.min_msgs_range",
            locale,
            min_val=MIN_REPORT_MIN_MESSAGES,
            max_val=MAX_REPORT_MIN_MESSAGES,
        )
        await _send_panel_message(
            message.bot,
            message.chat.id,
            t("adm.err.retry_or_cancel", locale, error=err),
        )
        return

    await state.clear()
    async with session_factory.begin() as session:
        chat = await chat_repo.get_chat(session, chat_id)
        if chat is None:
            await _send_panel_message(
                message.bot,
                message.chat.id,
                t("common.alert.chat_not_found", locale, chat_id=chat_id),
            )
            return
        cfg = await r_repo.upsert_config(session, chat_id, min_messages=val)
    toast = t("adm.rpt.toast.min_updated", locale, val=val)
    text = f"✅ {html.escape(toast)}\n\n{render_admin_report_text(chat, cfg, locale=locale)}"
    await _send_panel_message(
        message.bot,
        message.chat.id,
        text,
        reply_markup=build_admin_report_keyboard(chat_id, cfg, locale=locale),
        is_html=True,
    )


async def _safe_callback_answer(
    callback: CallbackQuery, text: str | None = None, *, show_alert: bool = False
) -> None:
    """容错响应回调：大群聚合若超过 10s 回调有效期，忽略 query is too old 避免中断发送。"""
    try:
        await callback.answer(text, show_alert=show_alert)
    except TelegramBadRequest:
        pass


@admin_router.callback_query(F.data.startswith("adm:rpt_prev:"), SuperAdminFilter())
async def cb_admin_report_preview(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    aggregator: ReportAggregatorService = report_aggregator,
) -> None:
    """在超管私聊中即时渲染并预览目标群组的日/周/月报卡片（不向目标群发送）。"""
    await state.clear()
    locale = resolve_admin_locale(callback)
    chat_id, report_type = _parse_report_action_cb(callback.data)
    if chat_id is None or report_type is None:
        await callback.answer(t("adm.err.invalid_param", locale), show_alert=True)
        return
    chat = await _get_chat_or_alert(callback, session_factory, chat_id, chat_repo, locale=locale)
    if not chat:
        return

    await _safe_callback_answer(callback, t("adm.rpt.toast.preview_sending", locale))
    dm_chat_id = callback.message.chat.id if callback.message else callback.from_user.id

    # 手动预览统一统计当前进行中周期（零点定时 ReportWorker 仍结算上一完整周期）
    data = await aggregator.build_report(
        session_factory,
        chat_id=chat_id,
        report_type=report_type,
        current_period=True,
    )
    if data is None or data.total_messages == 0:
        await _send_panel_message(
            callback.bot,
            dm_chat_id,
            t(
                "adm.rpt.toast.preview_empty",
                locale,
                name=t(f"report.name.{report_type}", locale),
                date_range=data.period.date_range_label if data else "-",
            ),
        )
        return

    probe_bot = bot_manager.get_bot(getattr(chat, "bot_id", None)) or callback.bot
    chat_username = await resolve_chat_username_safe(probe_bot, chat_id)
    await send_report_card(
        callback.bot,
        dm_chat_id,
        data,
        chat_username=chat_username,
        disable_notification=False,
    )
