"""管理员面板键盘与文本渲染（控制台首页、群组列表、代理群组选择与子模块统一重导出）。"""

import html

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from src.bot.manager import bot_manager
from src.bot.utils.throttler import get_flow_control_stats
from src.db.models import ChatLLMConfig
from src.db.repositories import ChatRepository
from src.db.repositories import chat_repo as default_chat_repo
from src.db.repositories.llm import LLMRepository
from src.db.repositories.llm import llm_repo as default_llm_repo
from src.db.session import SessionFactory
from src.i18n import t
from src.services.billing import GLOBAL_CONFIG_CHAT_ID

from .bot_keyboards import (
    _build_assign_bot_keyboard,
    _build_bot_detail_keyboard,
    _build_bots_keyboard,
)
from .chat_menu_keyboards import (
    _build_chat_menu_keyboard,
    _format_flow_summary,
    _get_chat_menu_bundle,
    _load_basic_settings_parts,
    _refresh_basic_settings,
    _refresh_chat_menu,
    _render_chat_menu_text,
)
from .group_keyboards import (
    _build_basic_settings_keyboard,
    _build_chat_lang_menu_keyboard,
    _build_flowctl_keyboard,
    _build_tzmenu_keyboard,
    _format_chat_lang_display,
    _render_basic_settings_text,
    _render_chat_lang_menu_text,
    _render_flowctl_text,
)
from .utils import _build_pagination_row, _paginate_items

__all__ = [
    "GROUPS_PAGE_SIZE",
    "_build_assign_bot_keyboard",
    "_build_basic_settings_keyboard",
    "_build_bot_detail_keyboard",
    "_build_bots_keyboard",
    "_build_chat_lang_menu_keyboard",
    "_build_chat_menu_keyboard",
    "_build_flowctl_keyboard",
    "_build_groups_keyboard",
    "_build_proxy_chat_keyboard",
    "_build_root_keyboard",
    "_build_tzmenu_keyboard",
    "_filter_chats",
    "_format_chat_lang_display",
    "_format_flow_summary",
    "_get_chat_menu_bundle",
    "_load_basic_settings_parts",
    "_load_root_overview",
    "_refresh_basic_settings",
    "_refresh_chat_menu",
    "_render_basic_settings_text",
    "_render_chat_lang_menu_text",
    "_render_chat_menu_text",
    "_render_flowctl_text",
    "_render_groups_text",
    "_render_proxy_chats_text",
    "_render_root_text",
    "get_flow_control_stats",
]

GROUPS_PAGE_SIZE = 6


def _build_root_keyboard(*, locale: str | None = None) -> InlineKeyboardMarkup:
    """构建控制台首页键盘（日常运营入口 + 全局配置中心 + 语言快捷切换）。"""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=t("adm.btn.groups", locale), callback_data="adm:groups"),
                InlineKeyboardButton(text=t("adm.btn.proxy", locale), callback_data="adm:proxy"),
            ],
            [
                InlineKeyboardButton(text=t("adm.btn.bots", locale), callback_data="adm:bots"),
                InlineKeyboardButton(text=t("adm.btn.personas", locale), callback_data="adm:personas:0"),
            ],
            [
                InlineKeyboardButton(text=t("adm.btn.gcfg", locale), callback_data="adm:gcfg"),
                InlineKeyboardButton(text=t("adm.btn.mcp_oauth", locale), callback_data="adm:mo:p:0"),
            ],
            [
                InlineKeyboardButton(
                    text=t("adm.btn.lang_toggle", locale), callback_data="adm:lang_toggle"
                ),
            ],
        ]
    )


def _render_root_text(
    total_chats: int | None = None,
    active_chats: int | None = None,
    active_bots: int | None = None,
    has_main_model: bool | None = None,
    *,
    locale: str | None = None,
) -> str:
    """渲染控制台首页文本（受控 HTML，支持可选全局概览计数与冷启动引导）。"""
    overview = ""
    if total_chats is not None and active_chats is not None:
        bot_part = (
            t("adm.root.bot_part", locale, count=active_bots) if active_bots is not None else ""
        )
        overview = t(
            "adm.root.overview",
            locale,
            total=total_chats,
            active=active_chats,
            bot_part=bot_part,
        )
    setup_hints: list[str] = []
    if has_main_model is False:
        setup_hints.append(t("adm.root.hint_no_model", locale))
    if total_chats and active_chats == 0:
        setup_hints.append(t("adm.root.hint_no_active", locale))
    hint_block = ("\n".join(setup_hints) + "\n\n") if setup_hints else ""
    return t("adm.root.body", locale, overview=overview, hint_block=hint_block)


async def _load_root_overview(
    session_factory: SessionFactory | None,
    chat_repo: ChatRepository = default_chat_repo,
    llm_repo: LLMRepository = default_llm_repo,
) -> tuple[int | None, int | None, int | None, bool | None]:
    """短只读事务查询控制台首页全局计数与主模型就绪状态；未传 session_factory 时跳过。"""
    if session_factory is None:
        return None, None, None, None
    try:
        async with session_factory() as session:
            chats = await chat_repo.list_all_chats(session)
            has_main_model: bool | None = None
            try:
                binding = await llm_repo.get_binding(session, GLOBAL_CONFIG_CHAT_ID)
                if binding is None:
                    has_main_model = False
                elif isinstance(binding, ChatLLMConfig):
                    has_main_model = binding.main_model_id is not None
            except Exception:
                has_main_model = None
        return (
            len(chats),
            sum(1 for c in chats if c.is_active),
            len(bot_manager.get_all_bots()),
            has_main_model,
        )
    except Exception:
        return None, None, None, None


def _filter_chats(chats: list, status_filter: str = "all") -> list:
    """按启用状态筛选群组列表。"""
    if status_filter == "active":
        return [c for c in chats if c.is_active]
    if status_filter == "inactive":
        return [c for c in chats if not c.is_active]
    return list(chats)


def _render_groups_text(
    chats: list, status_filter: str = "all", *, locale: str | None = None
) -> str:
    """渲染群组列表顶部概览文本（受控 HTML）。"""
    total = len(chats)
    active = sum(1 for c in chats if c.is_active)
    inactive = total - active
    filter_key = status_filter if status_filter in ("all", "active", "inactive") else "all"
    cur_label = t(f"adm.groups.filter.{filter_key}", locale)
    return t(
        "adm.groups.header",
        locale,
        total=total,
        active=active,
        inactive=inactive,
        filter_label=html.escape(cur_label),
    )


def _build_groups_keyboard(
    chats: list, status_filter: str = "all", page: int = 0, *, locale: str | None = None
) -> InlineKeyboardMarkup:
    """构建带状态筛选 Tab 与分页导航的群组列表键盘。"""
    total = len(chats)
    active_cnt = sum(1 for c in chats if c.is_active)
    inactive_cnt = total - active_cnt
    filter_specs = [
        ("all", t("adm.groups.filter_btn.all", locale, count=total)),
        ("active", f"🟢 ({active_cnt})"),
        ("inactive", f"🔴 ({inactive_cnt})"),
    ]
    filter_row = [
        InlineKeyboardButton(
            text=f"{'✅ ' if status_filter == key else ''}{label}",
            callback_data=f"adm:groups:{key}:0",
        )
        for key, label in filter_specs
    ]
    filtered = _filter_chats(chats, status_filter)
    page_items, cur_page, total_pages = _paginate_items(filtered, page, GROUPS_PAGE_SIZE)

    rows: list[list[InlineKeyboardButton]] = [filter_row]
    for c in page_items:
        icon = "🟢" if c.is_active else "🔴"
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{icon} {c.title or f'Chat {c.chat_id}'}",
                    callback_data=f"adm:menu:{c.chat_id}",
                )
            ]
        )
    if not page_items:
        rows.append(
            [InlineKeyboardButton(text=t("adm.groups.filter_empty", locale), callback_data="adm:noop")]
        )

    nav_row = _build_pagination_row(
        cur_page, total_pages, f"adm:groups:{status_filter}", locale=locale
    )
    if nav_row:
        rows.append(nav_row)
    rows.append([InlineKeyboardButton(text=t("adm.btn.back_root", locale), callback_data="adm:root")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _render_proxy_chats_text(chats: list, *, locale: str | None = None) -> str:
    return t("adm.proxy.list_header", locale, count=len(chats))


def _build_proxy_chat_keyboard(
    chats: list, page: int = 0, *, locale: str | None = None
) -> InlineKeyboardMarkup:
    """构建带分页导航的代理对话群组选择键盘。"""
    page_items, cur_page, total_pages = _paginate_items(chats, page, GROUPS_PAGE_SIZE)
    rows: list[list[InlineKeyboardButton]] = []
    for c in page_items:
        icon = "🟢" if c.is_active else "🔴"
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{icon} {c.title or f'Chat {c.chat_id}'}",
                    callback_data=f"proxy_chat:{c.chat_id}",
                )
            ]
        )
    nav_row = _build_pagination_row(cur_page, total_pages, "adm:proxy:p", locale=locale)
    if nav_row:
        rows.append(nav_row)
    rows.append([InlineKeyboardButton(text=t("adm.btn.back_root", locale), callback_data="adm:root")])
    return InlineKeyboardMarkup(inline_keyboard=rows)
