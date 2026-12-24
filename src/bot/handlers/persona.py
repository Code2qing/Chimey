"""群组内 /persona 预设人设查看与群管理员切换处理器。"""

import logging
import re
from typing import Any

import redis.asyncio as aioredis
from aiogram import Bot, F, Router
from aiogram.filters import Filter
from aiogram.types import CallbackQuery, InaccessibleMessage, Message
from sqlalchemy.exc import IntegrityError

from src.bot.handlers.admin.utils import _parse_cb_int, _send_panel_message
from src.bot.handlers.persona_panel import (
    GROUP_PERSONA_PAGE_SIZE,  # noqa: F401  re-export
    build_group_persona_panel_keyboard,
    edit_group_panel,
    render_group_persona_panel_text,
)
from src.bot.manager import bot_manager
from src.bot.utils.chat_status import get_chat_language, get_or_elect_chat_bot, is_chat_active
from src.config import settings
from src.db.redis import get_redis_client
from src.db.repositories import ChatRepository, PersonaPresetRepository
from src.db.repositories import chat_repo as default_chat_repo
from src.db.repositories import persona_repo as default_persona_repo
from src.db.session import SessionFactory
from src.i18n import extract_telegram_language_code, resolve_chat_locale, t
from src.services.persona import resolve_chat_persona

logger = logging.getLogger("chimey.persona")

persona_router = Router(name="persona_router")

_PERSONA_CMD_RE = re.compile(r"^/persona(?:@([A-Za-z0-9_]+))?(?:\s|$)", re.IGNORECASE)


def _is_group_persona_sender(message: Message) -> bool:
    """允许群内真人成员与匿名管理员触发 /persona。"""
    if not message or message.chat.type not in ("group", "supergroup"):
        return False
    if message.sender_chat and message.sender_chat.id == message.chat.id:
        return True
    return bool(message.from_user and not message.from_user.is_bot)


def _is_accessible_group_message(callback: CallbackQuery) -> bool:
    """检查回调消息存在、可访问且位于群组/超级群中。"""
    msg = callback.message
    if msg is None or isinstance(msg, InaccessibleMessage):
        return False
    return getattr(getattr(msg, "chat", None), "type", None) in ("group", "supergroup")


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


async def check_group_persona_permission(
    bot: Bot, chat_id: int, user_id: int
) -> tuple[bool, bool]:
    """校验群内操作人设权限，返回 `(是否允许, 是否为匿名管理员)`。"""
    is_super_admin = user_id in set(settings.SUPER_ADMIN_IDS)
    try:
        member = await bot.get_chat_member(chat_id, user_id)
    except Exception as exc:
        if is_super_admin:
            return True, False
        logger.warning("校验群管权限失败 (chat=%s, user=%s): %s", chat_id, user_id, exc)
        return False, False
    is_anonymous = bool(getattr(member, "is_anonymous", False))
    if is_super_admin:
        return True, is_anonymous
    status = getattr(member, "status", None)
    if status == "creator":
        return True, is_anonymous
    allowed = status == "administrator" and bool(getattr(member, "can_change_info", False))
    return allowed, is_anonymous


async def has_group_persona_permission(bot: Bot, chat_id: int, user_id: int) -> bool:
    """校验用户是否具有更改本群人设的权限：群主、具备 can_change_info 的群管或超管。"""
    allowed, _is_anon = await check_group_persona_permission(bot, chat_id, user_id)
    return allowed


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


def _format_operator_name(
    callback: CallbackQuery, *, is_anonymous: bool = False, locale: str | None = None
) -> str:
    if is_anonymous:
        return t("persona.operator.anonymous", locale)
    user = callback.from_user
    if not user:
        return t("persona.operator.admin", locale)
    return user.full_name or (f"@{user.username}" if user.username else t("persona.operator.admin", locale))


def _resolve_persona_locale(chat: Any = None, event: Any = None) -> str:
    raw_lang = getattr(chat, "language", None) if chat is not None else None
    return resolve_chat_locale(
        raw_lang if isinstance(raw_lang, str) else None,
        client_language_code=extract_telegram_language_code(event),
    )


async def _verify_group_mutation_access(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    chat_repo: ChatRepository,
    persona_repo: PersonaPresetRepository,
    page: int,
) -> tuple[Any, list[Any], bool] | None:
    """统一校验群内切换人设时的群聊环境、管理员权限、激活状态与自定义锁定。"""
    fallback_locale = _resolve_persona_locale(None, callback)
    if not _is_accessible_group_message(callback):
        alert = (
            t("persona.alert.expired", fallback_locale)
            if isinstance(callback.message, InaccessibleMessage)
            else t("persona.alert.group_only", fallback_locale)
        )
        await callback.answer(alert, show_alert=True)
        return None
    chat_id = callback.message.chat.id
    user_id = callback.from_user.id if callback.from_user else 0
    allowed, is_anonymous = await check_group_persona_permission(callback.bot, chat_id, user_id)
    if not allowed:
        await callback.answer(t("persona.alert.no_permission", fallback_locale), show_alert=True)
        return None
    chat, presets = await _load_group_persona_bundle(
        session_factory, chat_id, chat_repo, persona_repo
    )
    locale = _resolve_persona_locale(chat, callback)
    if not chat or not chat.is_active:
        await callback.answer(t("persona.alert.inactive", locale), show_alert=True)
        return None
    if resolve_chat_persona(chat).mode == "custom":
        await edit_group_panel(
            callback,
            render_group_persona_panel_text(chat, presets, page=page, locale=locale),
            build_group_persona_panel_keyboard(chat, presets, page=page, locale=locale),
        )
        await callback.answer(t("persona.alert.locked_custom", locale), show_alert=True)
        return None
    return chat, presets, is_anonymous


async def _apply_group_persona_update(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    chat_repo: ChatRepository,
    persona_repo: PersonaPresetRepository,
    *,
    chat: Any,
    preset_id: int | None,
    page: int,
    is_anonymous: bool,
    success_toast: str,
) -> None:
    """执行群内原子条件人设更新，兜底处理并发删除预设与并发锁定/停用竞态。"""
    chat_id = callback.message.chat.id
    chat_title = callback.message.chat.title or getattr(chat, "title", None)
    try:
        async with session_factory.begin() as session:
            updated = await chat_repo.update_persona_preset_if_unlocked(
                session, chat_id=chat_id, persona_preset_id=preset_id, title=chat_title
            )
    except IntegrityError:
        latest_chat, latest_presets = await _load_group_persona_bundle(
            session_factory, chat_id, chat_repo, persona_repo
        )
        locale = _resolve_persona_locale(latest_chat, callback)
        await edit_group_panel(
            callback,
            render_group_persona_panel_text(latest_chat, latest_presets, page=0, locale=locale),
            build_group_persona_panel_keyboard(latest_chat, latest_presets, page=0, locale=locale),
        )
        await callback.answer(t("persona.alert.preset_missing", locale), show_alert=True)
        return

    refreshed_chat, refreshed_presets = await _load_group_persona_bundle(
        session_factory, chat_id, chat_repo, persona_repo
    )
    locale = _resolve_persona_locale(refreshed_chat, callback)
    if not updated:
        await edit_group_panel(
            callback,
            render_group_persona_panel_text(refreshed_chat, refreshed_presets, page=page, locale=locale),
            build_group_persona_panel_keyboard(refreshed_chat, refreshed_presets, page=page, locale=locale),
        )
        if refreshed_chat is None:
            reason = t("persona.alert.chat_missing", locale)
        elif resolve_chat_persona(refreshed_chat).mode == "custom":
            reason = t("persona.alert.locked_custom", locale)
        else:
            reason = t("persona.alert.inactive", locale)
        await callback.answer(reason, show_alert=True)
        return

    operator_name = _format_operator_name(callback, is_anonymous=is_anonymous, locale=locale)
    await edit_group_panel(
        callback,
        render_group_persona_panel_text(
            refreshed_chat, refreshed_presets, page=page, operator_name=operator_name, locale=locale
        ),
        build_group_persona_panel_keyboard(refreshed_chat, refreshed_presets, page=page, locale=locale),
    )
    await callback.answer(success_toast)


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
    locale = _resolve_persona_locale(chat, message)
    text = render_group_persona_panel_text(chat, presets, page=0, locale=locale)
    kb = build_group_persona_panel_keyboard(chat, presets, page=0, locale=locale)
    await _send_panel_message(
        message.bot,
        message.chat.id,
        text,
        reply_markup=kb,
        is_html=True,
        reply_to_message_id=message.message_id,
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
    fallback_locale = _resolve_persona_locale(None, callback)
    if not _is_accessible_group_message(callback):
        if isinstance(callback.message, InaccessibleMessage):
            await callback.answer(t("persona.alert.expired", fallback_locale), show_alert=True)
        else:
            await callback.answer()
        return
    page = max(0, _parse_cb_int(callback.data, 2) or 0)
    chat, presets = await _load_group_persona_bundle(
        session_factory, callback.message.chat.id, chat_repo, persona_repo
    )
    locale = _resolve_persona_locale(chat, callback)
    if not chat or not chat.is_active:
        await callback.answer(t("persona.alert.inactive_short", locale), show_alert=True)
        return
    await edit_group_panel(
        callback,
        render_group_persona_panel_text(chat, presets, page=page, locale=locale),
        build_group_persona_panel_keyboard(chat, presets, page=page, locale=locale),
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
        await callback.answer(
            t("persona.alert.invalid_param", _resolve_persona_locale(None, callback)),
            show_alert=True,
        )
        return
    verified = await _verify_group_mutation_access(
        callback, session_factory, chat_repo, persona_repo, page
    )
    if verified is None:
        return
    chat, presets, is_anonymous = verified
    locale = _resolve_persona_locale(chat, callback)
    target = next((p for p in presets if p.id == preset_id), None)
    if target is None:
        await edit_group_panel(
            callback,
            render_group_persona_panel_text(chat, presets, page=0, locale=locale),
            build_group_persona_panel_keyboard(chat, presets, page=0, locale=locale),
        )
        await callback.answer(t("persona.alert.preset_missing", locale), show_alert=True)
        return
    await _apply_group_persona_update(
        callback,
        session_factory,
        chat_repo,
        persona_repo,
        chat=chat,
        preset_id=preset_id,
        page=page,
        is_anonymous=is_anonymous,
        success_toast=t("persona.toast.switched", locale, name=target.name),
    )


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
    chat, _presets, is_anonymous = verified
    locale = _resolve_persona_locale(chat, callback)
    await _apply_group_persona_update(
        callback,
        session_factory,
        chat_repo,
        persona_repo,
        chat=chat,
        preset_id=None,
        page=page,
        is_anonymous=is_anonymous,
        success_toast=t("persona.toast.reset", locale),
    )


@persona_router.callback_query(F.data == "grp_persona:close")
async def cb_group_persona_close(
    callback: CallbackQuery,
    session_factory: SessionFactory | None = None,
    redis_client: aioredis.Redis | None = None,
) -> None:
    """群管理员点击关闭（删除或收起）群内人设面板。"""
    locale = _resolve_persona_locale(None, callback)
    if not _is_accessible_group_message(callback):
        if isinstance(callback.message, InaccessibleMessage):
            await callback.answer(t("persona.alert.expired", locale), show_alert=True)
        else:
            await callback.answer()
        return
    chat_id = callback.message.chat.id
    if redis_client is not None or session_factory is not None:
        r = redis_client or get_redis_client()
        chat_lang = await get_chat_language(r, chat_id, session_factory=session_factory)
        locale = resolve_chat_locale(
            chat_lang,
            client_language_code=extract_telegram_language_code(callback),
        )
    user_id = callback.from_user.id if callback.from_user else 0
    if not await has_group_persona_permission(callback.bot, chat_id, user_id):
        await callback.answer(t("persona.alert.no_permission_close", locale), show_alert=True)
        return
    try:
        await callback.message.delete()
    except Exception:
        try:
            await callback.message.edit_text(t("persona.closed_text", locale), reply_markup=None)
        except Exception:
            pass
    await callback.answer(t("persona.toast.closed", locale))
