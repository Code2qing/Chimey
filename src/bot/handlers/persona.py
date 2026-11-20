"""群组内 /persona 预设人设查看与群管理员切换面板。"""

import logging
import re
from collections.abc import Sequence
from typing import Any

import redis.asyncio as aioredis
from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Filter
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from src.bot.manager import bot_manager
from src.bot.utils.chat_status import get_or_elect_chat_bot, is_chat_active
from src.bot.utils.sender import markdown_to_telegram_html
from src.config import settings
from src.db.redis import get_redis_client
from src.db.repositories import ChatRepository, PersonaPresetRepository
from src.db.repositories import chat_repo as default_chat_repo
from src.db.repositories import persona_repo as default_persona_repo
from src.db.session import SessionFactory
from src.services.persona import resolve_chat_persona, truncate_label

logger = logging.getLogger("memoflow.persona")

persona_router = Router(name="persona_router")

GROUP_PERSONA_PAGE_SIZE = 6
_PERSONA_CMD_RE = re.compile(r"^/persona(?:@([A-Za-z0-9_]+))?(?:\s|$)", re.IGNORECASE)
_NO_PERMISSION_ALERT = "仅限具有「修改群组信息」权限的群管理员操作"
_LOCKED_CUSTOM_ALERT = "当前为超管维护的自定义人设，暂不支持在群内修改"


def _is_group_persona_sender(message: Message) -> bool:
    """允许群内真人成员与匿名管理员触发 /persona。"""
    if not message or message.chat.type not in ("group", "supergroup"):
        return False
    if message.sender_chat and message.sender_chat.id == message.chat.id:
        return True
    return bool(message.from_user and not message.from_user.is_bot)


class GroupPersonaCommandFilter(Filter):
    """匹配已激活群组中的 /persona 或 /persona@bot 命令（裸命令由负责 Bot 独占响应）。"""

    async def __call__(
        self,
        message: Message,
        bot: Bot,
        session_factory: SessionFactory | None = None,
        redis_client: aioredis.Redis | None = None,
    ) -> bool:
        if not _is_group_persona_sender(message):
            return False
        raw_text = (message.text or "").strip()
        match = _PERSONA_CMD_RE.match(raw_text)
        if not match:
            return False
        r = redis_client or get_redis_client()
        if not await is_chat_active(r, message.chat.id, session_factory=session_factory):
            return False
        target_username = (match.group(1) or "").lower()
        bot_info = await bot.get_me()
        bot_username = (bot_info.username or "").lower()
        if target_username:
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


async def has_group_persona_permission(bot: Bot, chat_id: int, user_id: int) -> bool:
    """校验用户是否具有更改本群人设的权限：群主、具备 can_change_info 的群管或超管。"""
    if user_id in set(settings.SUPER_ADMIN_IDS):
        return True
    try:
        member = await bot.get_chat_member(chat_id, user_id)
    except Exception as exc:
        logger.warning("校验群管权限失败 (chat=%s, user=%s): %s", chat_id, user_id, exc)
        return False
    status = getattr(member, "status", None)
    if status == "creator":
        return True
    return status == "administrator" and bool(getattr(member, "can_change_info", False))


def _paginate_presets(
    presets: Sequence[Any], page: int, page_size: int = GROUP_PERSONA_PAGE_SIZE
) -> tuple[list[Any], int, int]:
    total_pages = max(1, (len(presets) + page_size - 1) // page_size)
    cur_page = max(0, min(page, total_pages - 1))
    start = cur_page * page_size
    return list(presets[start : start + page_size]), cur_page, total_pages


def _render_group_persona_panel_text(
    chat: Any,
    presets: Sequence[Any],
    page: int = 0,
    operator_name: str | None = None,
) -> str:
    """渲染群内 /persona 面板正文（仅展示名称与对外简介，严格隐藏底层提示词）。"""
    state = resolve_chat_persona(chat)
    lines = ["🎭 **本群 AI 人设**"]
    if state.mode == "custom":
        lines.append("\n当前人设：🔒 **自定义人设**（由机器人超管统一维护，暂不支持在群内修改）")
        return "\n".join(lines)

    if state.mode == "preset" and state.preset_name:
        current_line = f"\n当前人设：🎭 **{state.preset_name}**"
        if state.preset_description:
            current_line += f"\n简介：{state.preset_description}"
        lines.append(current_line)
    else:
        lines.append("\n当前人设：⚙️ **系统默认**")

    if operator_name:
        lines.append(f"（最近由 {operator_name} 切换）")

    if not presets:
        lines.append("\n当前尚未配置任何预设人设，请联系机器人管理员添加。")
        return "\n".join(lines)

    page_items, cur_page, total_pages = _paginate_presets(presets, page)
    page_hint = f"（第 {cur_page + 1}/{total_pages} 页）" if total_pages > 1 else ""
    lines.append(f"\n**可选预设人设**{page_hint}：")
    for preset in page_items:
        marker = "✅ " if state.mode == "preset" and state.preset_id == preset.id else "• "
        desc_part = f" — {preset.description}" if preset.description else ""
        lines.append(f"{marker}**{preset.name}**{desc_part}")
    lines.append("\n💡 仅具有「修改群组信息」权限的群管理员可点击下方按钮切换。")
    return "\n".join(lines)


def _build_group_persona_nav_row(cur_page: int, total_pages: int) -> list[InlineKeyboardButton]:
    """构建群内人设面板分页导航行；仅 1 页时返回空列表。"""
    if total_pages <= 1:
        return []
    nav_row: list[InlineKeyboardButton] = []
    if cur_page > 0:
        nav_row.append(
            InlineKeyboardButton(text="⬅️ 上一页", callback_data=f"grp_persona:page:{cur_page - 1}")
        )
    nav_row.append(
        InlineKeyboardButton(text=f"{cur_page + 1} / {total_pages}", callback_data="grp_persona:noop")
    )
    if cur_page + 1 < total_pages:
        nav_row.append(
            InlineKeyboardButton(text="➡️ 下一页", callback_data=f"grp_persona:page:{cur_page + 1}")
        )
    return nav_row


def _build_group_persona_panel_keyboard(
    chat: Any, presets: Sequence[Any], page: int = 0
) -> InlineKeyboardMarkup:
    """构建群内 /persona 面板内联键盘。"""
    state = resolve_chat_persona(chat)
    if state.mode == "custom":
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="✖️ 关闭", callback_data="grp_persona:close")]
            ]
        )

    page_items, cur_page, total_pages = _paginate_presets(presets, page)
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text=f"{'✅ ' if (state.mode == 'preset' and state.preset_id == preset.id) else '🎭 '}"
                f"{truncate_label(preset.name, 24)}",
                callback_data=f"grp_persona:set:{preset.id}:{cur_page}",
            )
        ]
        for preset in page_items
    ]
    nav_row = _build_group_persona_nav_row(cur_page, total_pages)
    if nav_row:
        rows.append(nav_row)

    footer_row: list[InlineKeyboardButton] = []
    if state.mode == "preset":
        footer_row.append(
            InlineKeyboardButton(
                text="🔄 恢复系统默认", callback_data=f"grp_persona:reset:{cur_page}"
            )
        )
    footer_row.append(InlineKeyboardButton(text="✖️ 关闭", callback_data="grp_persona:close"))
    rows.append(footer_row)
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _load_group_persona_bundle(
    session_factory: SessionFactory,
    chat_id: int,
    chat_repo: ChatRepository,
    persona_repo: PersonaPresetRepository,
):
    async with session_factory() as session:
        chat = await chat_repo.get_chat(session, chat_id)
        presets = await persona_repo.list_presets(session)
    return chat, presets


async def _edit_group_panel(
    callback: CallbackQuery, text: str, reply_markup: InlineKeyboardMarkup
) -> None:
    if not callback.message:
        return
    html_text = markdown_to_telegram_html(text)
    try:
        await callback.message.edit_text(html_text, parse_mode="HTML", reply_markup=reply_markup)
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            logger.warning("刷新群内人设面板失败: %s", exc)


def _parse_cb_int(data: str | None, index: int) -> int | None:
    if not data:
        return None
    parts = data.split(":")
    if len(parts) <= index:
        return None
    try:
        return int(parts[index])
    except ValueError:
        return None


def _format_operator_name(callback: CallbackQuery) -> str:
    user = callback.from_user
    if not user:
        return "管理员"
    return user.full_name or (f"@{user.username}" if user.username else "管理员")


async def _verify_group_mutation_access(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    chat_repo: ChatRepository,
    persona_repo: PersonaPresetRepository,
    page: int,
) -> tuple[Any, list[Any]] | None:
    """统一校验群内切换人设时的群聊环境、管理员权限、激活状态与自定义锁定。"""
    if not callback.message or callback.message.chat.type not in ("group", "supergroup"):
        await callback.answer("请在群组内操作", show_alert=True)
        return None
    chat_id = callback.message.chat.id
    user_id = callback.from_user.id if callback.from_user else 0
    if not await has_group_persona_permission(callback.bot, chat_id, user_id):
        await callback.answer(_NO_PERMISSION_ALERT, show_alert=True)
        return None
    chat, presets = await _load_group_persona_bundle(
        session_factory, chat_id, chat_repo, persona_repo
    )
    if not chat or not chat.is_active:
        await callback.answer("本群尚未激活，无法修改人设", show_alert=True)
        return None
    if resolve_chat_persona(chat).mode == "custom":
        await _edit_group_panel(
            callback,
            _render_group_persona_panel_text(chat, presets, page=page),
            _build_group_persona_panel_keyboard(chat, presets, page=page),
        )
        await callback.answer(_LOCKED_CUSTOM_ALERT, show_alert=True)
        return None
    return chat, presets


@persona_router.message(GroupPersonaCommandFilter())
async def cmd_group_persona(
    message: Message,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    persona_repo: PersonaPresetRepository = default_persona_repo,
) -> None:
    """群内 /persona 命令：向所有群员展示当前人设与可选预设简介，管理员可点击按钮切换。"""
    chat, presets = await _load_group_persona_bundle(
        session_factory, message.chat.id, chat_repo, persona_repo
    )
    text = _render_group_persona_panel_text(chat, presets, page=0)
    kb = _build_group_persona_panel_keyboard(chat, presets, page=0)
    await message.bot.send_message(
        chat_id=message.chat.id,
        text=markdown_to_telegram_html(text),
        parse_mode="HTML",
        reply_to_message_id=message.message_id,
        reply_markup=kb,
    )


@persona_router.callback_query(F.data == "grp_persona:noop")
async def cb_group_persona_noop(callback: CallbackQuery) -> None:
    """群内人设面板分页指示器占位按钮。"""
    await callback.answer()


@persona_router.callback_query(F.data.startswith("grp_persona:page:"))
async def cb_group_persona_page(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    persona_repo: PersonaPresetRepository = default_persona_repo,
) -> None:
    """群内人设面板翻页（只读浏览，所有群员可翻页）。"""
    if not callback.message or callback.message.chat.type not in ("group", "supergroup"):
        await callback.answer()
        return
    page = max(0, _parse_cb_int(callback.data, 2) or 0)
    chat, presets = await _load_group_persona_bundle(
        session_factory, callback.message.chat.id, chat_repo, persona_repo
    )
    if not chat or not chat.is_active:
        await callback.answer("本群尚未激活", show_alert=True)
        return
    await _edit_group_panel(
        callback,
        _render_group_persona_panel_text(chat, presets, page=page),
        _build_group_persona_panel_keyboard(chat, presets, page=page),
    )
    await callback.answer()


@persona_router.callback_query(F.data.startswith("grp_persona:set:"))
async def cb_group_persona_set(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    persona_repo: PersonaPresetRepository = default_persona_repo,
) -> None:
    """群管理员点击切换本群预设人设。"""
    preset_id = _parse_cb_int(callback.data, 2)
    page = max(0, _parse_cb_int(callback.data, 3) or 0)
    if preset_id is None:
        await callback.answer("参数解析失败", show_alert=True)
        return
    verified = await _verify_group_mutation_access(
        callback, session_factory, chat_repo, persona_repo, page
    )
    if verified is None:
        return
    chat, presets = verified
    target = next((p for p in presets if p.id == preset_id), None)
    if target is None:
        await _edit_group_panel(
            callback,
            _render_group_persona_panel_text(chat, presets, page=0),
            _build_group_persona_panel_keyboard(chat, presets, page=0),
        )
        await callback.answer("该预设人设已不存在，列表已刷新", show_alert=True)
        return
    chat_id = callback.message.chat.id
    chat_title = callback.message.chat.title or getattr(chat, "title", None)
    async with session_factory.begin() as session:
        await chat_repo.update_persona_preset(
            session, chat_id=chat_id, persona_preset_id=preset_id, title=chat_title
        )
    refreshed_chat, refreshed_presets = await _load_group_persona_bundle(
        session_factory, chat_id, chat_repo, persona_repo
    )
    operator_name = _format_operator_name(callback)
    await _edit_group_panel(
        callback,
        _render_group_persona_panel_text(
            refreshed_chat, refreshed_presets, page=page, operator_name=operator_name
        ),
        _build_group_persona_panel_keyboard(refreshed_chat, refreshed_presets, page=page),
    )
    await callback.answer(f"已切换为「{target.name}」")


@persona_router.callback_query(F.data.startswith("grp_persona:reset:"))
async def cb_group_persona_reset(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    persona_repo: PersonaPresetRepository = default_persona_repo,
) -> None:
    """群管理员点击恢复系统默认人设。"""
    page = max(0, _parse_cb_int(callback.data, 2) or 0)
    verified = await _verify_group_mutation_access(
        callback, session_factory, chat_repo, persona_repo, page
    )
    if verified is None:
        return
    chat, _ = verified
    chat_id = callback.message.chat.id
    chat_title = callback.message.chat.title or getattr(chat, "title", None)
    async with session_factory.begin() as session:
        await chat_repo.update_persona_preset(
            session, chat_id=chat_id, persona_preset_id=None, title=chat_title
        )
    refreshed_chat, refreshed_presets = await _load_group_persona_bundle(
        session_factory, chat_id, chat_repo, persona_repo
    )
    operator_name = _format_operator_name(callback)
    await _edit_group_panel(
        callback,
        _render_group_persona_panel_text(
            refreshed_chat, refreshed_presets, page=page, operator_name=operator_name
        ),
        _build_group_persona_panel_keyboard(refreshed_chat, refreshed_presets, page=page),
    )
    await callback.answer("已恢复系统默认人设")


@persona_router.callback_query(F.data == "grp_persona:close")
async def cb_group_persona_close(callback: CallbackQuery) -> None:
    """群管理员点击关闭（删除或收起）群内人设面板。"""
    if not callback.message or callback.message.chat.type not in ("group", "supergroup"):
        await callback.answer()
        return
    user_id = callback.from_user.id if callback.from_user else 0
    if not await has_group_persona_permission(callback.bot, callback.message.chat.id, user_id):
        await callback.answer("仅限具有「修改群组信息」权限的群管理员关闭面板", show_alert=True)
        return
    try:
        await callback.message.delete()
    except Exception:
        try:
            await callback.message.edit_text("🎭 人设面板已关闭。", reply_markup=None)
        except Exception:
            pass
    await callback.answer("已关闭")
