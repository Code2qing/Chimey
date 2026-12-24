"""超级管理员控制台：🔐 MCP OAuth 授权会话查看、单个注销与一键全部下线。"""

from __future__ import annotations

import html
import logging
from collections.abc import Sequence
from datetime import UTC, datetime

from aiogram import F
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

from src.bot.filters.admin import SuperAdminFilter
from src.bot.handlers.admin import admin_router
from src.config import settings
from src.db.repositories.mcp_oauth_sessions import (
    MCPOAuthSessionRepository,
    MCPOAuthSessionSummary,
)
from src.db.repositories.mcp_oauth_sessions import (
    mcp_oauth_session_repo as default_oauth_session_repo,
)
from src.db.session import SessionFactory
from src.i18n import resolve_admin_locale, t
from src.mcp.oauth_constants import ADMIN_OAUTH_SESSIONS_LIMIT, TOKEN_GLOBAL_REVOKE_LOCK_KEY
from src.services.persona import truncate_label

from .utils import _build_confirm_keyboard, _build_pagination_row, _edit_panel, _paginate_items

logger = logging.getLogger("chimey.admin.mcp_oauth")

MCP_OAUTH_PAGE_SIZE = 5


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _fmt_utc(dt: datetime | None, *, locale: str | None = None) -> str:
    if dt is None:
        return t("adm.mo.unknown_time", locale)
    utc_dt = dt.astimezone(UTC) if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    return utc_dt.strftime("%Y-%m-%d %H:%M UTC")


def _session_label(item: MCPOAuthSessionSummary) -> str:
    raw_name = (item.client_name or "").strip()
    if raw_name:
        return raw_name
    return f"Client {item.client_id[:10]}"


def _parse_page(data: str | None, index: int) -> int:
    parts = (data or "").split(":")
    if len(parts) <= index:
        return 0
    try:
        return max(0, int(parts[index]))
    except ValueError:
        return 0


def _parse_family_and_page(data: str | None) -> tuple[str | None, int]:
    parts = (data or "").split(":")
    if len(parts) < 4:
        return None, 0
    family_id = parts[3].strip()
    if not family_id:
        return None, 0
    return family_id, _parse_page(data, 4)


def _render_oauth_sessions_text(
    sessions: Sequence[MCPOAuthSessionSummary],
    *,
    page: int = 0,
    error_hint: str | None = None,
    locale: str | None = None,
) -> str:
    """渲染 MCP OAuth 授权会话总览文本（受控 HTML）。"""
    status_tag = (
        t("adm.mo.status_on", locale)
        if settings.MCP_OAUTH_ENABLED
        else t("adm.mo.status_off", locale)
    )
    public_url = (settings.MCP_PUBLIC_URL or "").strip()
    url_line = t("adm.mo.public_url", locale, url=html.escape(public_url)) if public_url else ""
    header = t("adm.mo.header", locale, status=status_tag, url_line=url_line, count=len(sessions))
    if error_hint:
        return f"{header}\n⚠️ {html.escape(error_hint)}"
    if not sessions:
        return t("adm.mo.empty", locale, header=header)

    page_items, cur_page, total_pages = _paginate_items(sessions, page, MCP_OAUTH_PAGE_SIZE)
    lines = [header, t("adm.mo.list_title", locale, page=cur_page + 1, total=total_pages)]
    for idx, item in enumerate(page_items, start=cur_page * MCP_OAUTH_PAGE_SIZE + 1):
        safe_name = html.escape(_session_label(item))
        short_fid = html.escape(item.family_id[:8])
        lines.append(
            f"{idx}. <b>{safe_name}</b> (<code>{short_fid}</code>)\n"
            + t(
                "adm.mo.item_meta",
                locale,
                last=_fmt_utc(item.last_activity_at, locale=locale),
                exp=_fmt_utc(item.expires_at, locale=locale),
            )
        )
    lines.append(t("adm.mo.footer", locale))
    return "\n".join(lines)


def _build_oauth_sessions_keyboard(
    sessions: Sequence[MCPOAuthSessionSummary],
    *,
    page: int = 0,
    locale: str | None = None,
) -> InlineKeyboardMarkup:
    """构建带分页、单会话注销与一键全部下线的内联键盘。"""
    page_items, cur_page, total_pages = _paginate_items(sessions, page, MCP_OAUTH_PAGE_SIZE)
    rows: list[list[InlineKeyboardButton]] = []
    for item in page_items:
        label = truncate_label(_session_label(item), 18)
        short_fid = item.family_id[:6]
        rows.append(
            [
                InlineKeyboardButton(
                    text=t("adm.mo.btn.revoke", locale, label=label, fid=short_fid),
                    callback_data=f"adm:mo:cf:{item.family_id}:{cur_page}",
                )
            ]
        )

    nav_row = _build_pagination_row(cur_page, total_pages, "adm:mo:p", locale=locale)
    if nav_row:
        rows.append(nav_row)

    action_row = [
        InlineKeyboardButton(text=t("adm.mo.btn.refresh", locale), callback_data=f"adm:mo:p:{cur_page}")
    ]
    if sessions:
        action_row.append(
            InlineKeyboardButton(text=t("adm.mo.btn.revoke_all", locale), callback_data="adm:mo:ca")
        )
    rows.append(action_row)
    rows.append([InlineKeyboardButton(text=t("adm.btn.back_root", locale), callback_data="adm:root")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _load_and_render_sessions(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    *,
    page: int,
    repo: MCPOAuthSessionRepository,
    locale: str | None = None,
) -> None:
    eff_locale = locale or resolve_admin_locale(callback)
    try:
        async with session_factory() as session:
            sessions = await repo.list_active_sessions(
                session, _utc_now(), limit=ADMIN_OAUTH_SESSIONS_LIMIT
            )
    except Exception as exc:
        logger.warning("读取 MCP OAuth 活跃会话失败: %s", exc)
        text = _render_oauth_sessions_text(
            [],
            error_hint=t("adm.mo.err.load_fail", eff_locale),
            locale=eff_locale,
        )
        await _edit_panel(
            callback,
            text,
            _build_oauth_sessions_keyboard([], locale=eff_locale),
            is_html=True,
        )
        return

    text = _render_oauth_sessions_text(sessions, page=page, locale=eff_locale)
    kb = _build_oauth_sessions_keyboard(sessions, page=page, locale=eff_locale)
    await _edit_panel(callback, text, kb, is_html=True)


@admin_router.callback_query(
    (F.data == "adm:mo") | F.data.startswith("adm:mo:p:"),
    SuperAdminFilter(),
)
async def cb_admin_mcp_oauth_list(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    oauth_session_repo: MCPOAuthSessionRepository = default_oauth_session_repo,
) -> None:
    """进入或翻页刷新「🔐 MCP 授权」会话列表面板。"""
    await state.clear()
    locale = resolve_admin_locale(callback)
    page = _parse_page(callback.data, 3) if (callback.data or "").startswith("adm:mo:p:") else 0
    await _load_and_render_sessions(
        callback, session_factory, page=page, repo=oauth_session_repo, locale=locale
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:mo:cf:"), SuperAdminFilter())
async def cb_admin_mcp_oauth_confirm_revoke(
    callback: CallbackQuery,
    state: FSMContext,
) -> None:
    """单会话注销二次确认页。"""
    await state.clear()
    locale = resolve_admin_locale(callback)
    family_id, page = _parse_family_and_page(callback.data)
    if not family_id:
        await callback.answer(t("adm.bots.err.invalid_param", locale), show_alert=True)
        return
    short_fid = html.escape(family_id[:8])
    text = t("adm.mo.confirm_single", locale, fid=short_fid)
    kb = _build_confirm_keyboard(
        t("adm.mo.btn.confirm_single", locale),
        f"adm:mo:rf:{family_id}:{page}",
        f"adm:mo:p:{page}",
        locale=locale,
    )
    await _edit_panel(callback, text, kb, is_html=True)
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:mo:rf:"), SuperAdminFilter())
async def cb_admin_mcp_oauth_revoke_family(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    oauth_session_repo: MCPOAuthSessionRepository = default_oauth_session_repo,
) -> None:
    """执行单个 MCP OAuth 会话家族强制注销。"""
    await state.clear()
    locale = resolve_admin_locale(callback)
    family_id, page = _parse_family_and_page(callback.data)
    if not family_id:
        await callback.answer(t("adm.bots.err.invalid_param", locale), show_alert=True)
        return

    now = _utc_now()
    async with session_factory() as session:
        revoked = await oauth_session_repo.revoke_session_family(
            session, family_id=family_id, now=now
        )
        await session.commit()
    logger.info(
        "超管 %s 主动注销 MCP OAuth 会话 family=%s（吊销 %d 个令牌）",
        callback.from_user.id,
        family_id[:8],
        revoked,
    )

    await _load_and_render_sessions(
        callback, session_factory, page=page, repo=oauth_session_repo, locale=locale
    )
    if revoked > 0:
        await callback.answer(t("adm.mo.toast.revoked_single", locale, count=revoked), show_alert=True)
    else:
        await callback.answer(t("adm.mo.toast.already_revoked", locale), show_alert=True)


@admin_router.callback_query(F.data == "adm:mo:ca", SuperAdminFilter())
async def cb_admin_mcp_oauth_confirm_revoke_all(
    callback: CallbackQuery,
    state: FSMContext,
) -> None:
    """一键全部下线二次确认页。"""
    await state.clear()
    locale = resolve_admin_locale(callback)
    text = t("adm.mo.confirm_all", locale)
    kb = _build_confirm_keyboard(
        t("adm.mo.btn.confirm_all", locale), "adm:mo:ra", "adm:mo:p:0", locale=locale
    )
    await _edit_panel(callback, text, kb, is_html=True)
    await callback.answer()


@admin_router.callback_query(F.data == "adm:mo:ra", SuperAdminFilter())
async def cb_admin_mcp_oauth_revoke_all(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    oauth_session_repo: MCPOAuthSessionRepository = default_oauth_session_repo,
) -> None:
    """执行一键全部下线：吊销数据库中全部活跃 OAuth 令牌。"""
    await state.clear()
    locale = resolve_admin_locale(callback)
    now = _utc_now()
    async with session_factory() as session:
        revoked = await oauth_session_repo.revoke_all_active_sessions(
            session, now, global_lock_key=TOKEN_GLOBAL_REVOKE_LOCK_KEY
        )
        await session.commit()
    logger.info(
        "超管 %s 触发一键注销全部 MCP OAuth 会话（共吊销 %d 个令牌）",
        callback.from_user.id,
        revoked,
    )

    await _load_and_render_sessions(
        callback, session_factory, page=0, repo=oauth_session_repo, locale=locale
    )
    await callback.answer(t("adm.mo.toast.revoked_all", locale, count=revoked), show_alert=True)
