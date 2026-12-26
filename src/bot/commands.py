import logging

from aiogram import Bot
from aiogram.types import (
    BotCommand,
    BotCommandScopeAllGroupChats,
    BotCommandScopeAllPrivateChats,
    BotCommandScopeChat,
    BotCommandScopeDefault,
)

from src.config import settings
from src.i18n import LOCALE_EN, LOCALE_ZH_CN, resolve_global_locale, t

logger = logging.getLogger("chimey.commands")

_TG_LANGUAGE_MAP: tuple[tuple[str, str], ...] = (
    ("zh", LOCALE_ZH_CN),
    ("en", LOCALE_EN),
)


def build_admin_private_commands(locale: str = LOCALE_ZH_CN) -> list[BotCommand]:
    return [
        BotCommand(command="start", description=t("cmd.admin.start", locale)),
        BotCommand(command="chat", description=t("cmd.admin.chat", locale)),
        BotCommand(command="activate", description=t("cmd.admin.activate", locale)),
        BotCommand(command="exit", description=t("cmd.admin.exit", locale)),
        BotCommand(command="cancel", description=t("cmd.admin.cancel", locale)),
    ]


def build_user_private_commands(locale: str = LOCALE_ZH_CN) -> list[BotCommand]:
    return [BotCommand(command="start", description=t("cmd.user.start", locale))]


def build_group_commands(locale: str = LOCALE_ZH_CN) -> list[BotCommand]:
    return [
        BotCommand(command="ask", description=t("cmd.group.ask", locale)),
        BotCommand(command="persona", description=t("cmd.group.persona", locale)),
        BotCommand(command="memory", description=t("cmd.group.memory", locale)),
        BotCommand(command="groupmemory", description=t("cmd.group.groupmemory", locale)),
        BotCommand(command="report", description=t("cmd.group.report", locale)),
    ]


def build_default_commands(locale: str = LOCALE_ZH_CN) -> list[BotCommand]:
    return [
        BotCommand(command="ask", description=t("cmd.group.ask", locale)),
        BotCommand(command="start", description=t("cmd.default.start", locale)),
    ]


# 保持历史常量导出向后兼容
ADMIN_PRIVATE_COMMANDS = build_admin_private_commands(LOCALE_ZH_CN)
USER_PRIVATE_COMMANDS = build_user_private_commands(LOCALE_ZH_CN)


async def _register_for_language(
    bot: Bot, locale: str, language_code: str | None = None
) -> None:
    kw = {"language_code": language_code} if language_code else {}
    await bot.set_my_commands(
        commands=build_group_commands(locale),
        scope=BotCommandScopeAllGroupChats(),
        **kw,
    )
    await bot.set_my_commands(
        commands=build_user_private_commands(locale),
        scope=BotCommandScopeAllPrivateChats(),
        **kw,
    )
    admin_ids = settings.SUPER_ADMIN_IDS
    if isinstance(admin_ids, list):
        admin_cmds = build_admin_private_commands(locale)
        for admin_id in admin_ids:
            try:
                await bot.set_my_commands(
                    commands=admin_cmds,
                    scope=BotCommandScopeChat(chat_id=admin_id),
                    **kw,
                )
            except Exception as ex:
                logger.debug("为管理员 %s 注册专属命令菜单异常: %s", admin_id, ex)
    await bot.set_my_commands(
        commands=build_default_commands(locale),
        scope=BotCommandScopeDefault(),
        **kw,
    )


async def setup_bot_commands(bot: Bot) -> None:
    """按默认语言及 Telegram 原生多语言（zh / en）注册机器人快捷命令菜单。"""
    try:
        default_locale = resolve_global_locale()
        await _register_for_language(bot, default_locale, language_code=None)
        for tg_lang, locale in _TG_LANGUAGE_MAP:
            await _register_for_language(bot, locale, language_code=tg_lang)
        logger.info("Bot commands successfully registered with Telegram API.")
    except Exception as e:
        logger.warning(f"Failed to register bot commands with Telegram API: {e}")
