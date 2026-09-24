import asyncio
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import redis.asyncio as aioredis
from aiogram import F, Router
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from sqlalchemy.ext.asyncio import AsyncSession

from src.bot.filters.admin import SuperAdminFilter
from src.bot.states import AdminProxyChatState
from src.bot.utils.chat_status import set_chat_proactive_config
from src.bot.utils.sender import resolve_telegram_message_links, safe_send_message
from src.db.redis import get_redis_client
from src.db.repositories import (
    ChatRepository,
)
from src.db.repositories import (
    chat_repo as default_chat_repo,
)
from src.services.agent import AgentService
from src.services.memory import MemoryService
from src.services.proactive.state import ProactiveStateManager

admin_router = Router(name="admin_router")


async def _keep_typing_alive(bot, chat_id: int) -> None:
    """每 4 秒向 Telegram 发送一次 typing 状态以维持客户端界面的输入状态动画"""
    try:
        while True:
            await bot.send_chat_action(chat_id=chat_id, action="typing")
            await asyncio.sleep(4.0)
    except asyncio.CancelledError:
        pass


def parse_chat_id_and_arg(args_str: str | None) -> tuple[int | None, str | None]:
    """解析命令行参数中的群组 ID 与附加参数"""
    if not args_str:
        return None, None
    parts = args_str.strip().split(maxsplit=1)
    try:
        chat_id = int(parts[0])
    except ValueError:
        return None, None
    extra = parts[1].strip() if len(parts) > 1 else None
    return chat_id, extra


@admin_router.message(Command("start"), SuperAdminFilter())
async def cmd_admin_start(message: Message) -> None:
    bot = message.bot
    text = (
        "👑 **超级管理员控制台 (Memoflow)**\n\n"
        "您已登录超管后台，可在此私聊对已接入的群组进行配置。\n\n"
        "🛠 **管理指令列表**：\n"
        "- `/chats` - 列出所有已记录群组及其配置状态\n"
        "- `/chat [chat_id]` - 💬 选择或指定群组，在私聊中发起代理对话\n"
        "- `/exit` - 🔴 退出当前的群组代理对话模式\n"
        "- `/set_active <chat_id> <true|false>` - 启用或停用指定群组\n"
        "- `/timezone <chat_id> <时区>` - 设定群组时区 (如 `Asia/Shanghai`, `UTC`)\n"
        "- `/set_prompt <chat_id> [人设]` - 自定义群组人设 (不填人设则清除)\n"
        "- `/set_source <chat_id> <bot|userbot>` - 切换群组消息导入通道 (默认 `bot`)\n"
        "- `/set_proactive <chat_id> <on|off> [all|utility_only|banter_only]` - 开启/关闭群组AI自主讨论并设置模式\n"
        "- `/proactive_config <chat_id> [key=value...]` - 配置冷却时间与静默时段\n"
        "- `/proactive_stats <chat_id>` - 查看自主交互状态与频控统计\n"
        "- `/stats <chat_id>` - 查看指定群组的记忆统计与配置"
    )
    await safe_send_message(bot, message.chat.id, text, reply_to_message_id=message.message_id)


@admin_router.message(Command("start"), F.chat.type == "private")
async def cmd_user_start(message: Message) -> None:
    bot = message.bot
    text = (
        "👋 您好！我是 **Memoflow**，Telegram 群聊专属时空记忆智能体。\n\n"
        "✨ **核心功能**：\n"
        "1. **精准时空感知**：支持相对时间推算、群聊记忆溯源；\n"
        "2. **分级长程记忆**：短期引用树溯源与长期会话分块检索；\n"
        "3. **全模态元数据记忆**：记录文本、图片、语音、文档与转发信息。\n\n"
        "💡 **使用方法**：\n"
        "请将我添加到您的 Telegram 群组中并在群内 `@机器人` 或回复我的消息进行对话。\n\n"
        "⚠️ 注：系统管理与配置功能仅限超级管理员在私聊中使用。"
    )
    await safe_send_message(bot, message.chat.id, text, reply_to_message_id=message.message_id)


@admin_router.message(Command("chats"), SuperAdminFilter())
async def cmd_chats(
    message: Message,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
) -> None:
    bot = message.bot
    repo = chat_repo or default_chat_repo
    chats = await repo.list_all_chats(session)

    if not chats:
        await safe_send_message(
            bot,
            message.chat.id,
            "📋 当前暂无任何已记录的群组。",
            reply_to_message_id=message.message_id,
        )
        return

    lines = ["📋 **已托管群组列表**\n"]
    for idx, c in enumerate(chats, 1):
        status_tag = "🟢 已启用" if c.is_active else "🔴 未启用"
        prompt_tag = "已设置" if c.system_prompt else "默认"
        lines.append(
            f"{idx}. **{c.title}** (`{c.chat_id}`)\n"
            f"   状态: {status_tag} (`is_active={c.is_active}`)\n"
            f"   时区: `{c.timezone}` | 导入源: `{c.ingestion_source}` | 人设: {prompt_tag}"
        )

    text = "\n\n".join(lines)
    await safe_send_message(bot, message.chat.id, text, reply_to_message_id=message.message_id)


@admin_router.message(Command("set_active"), SuperAdminFilter())
async def cmd_set_active(
    message: Message,
    command: CommandObject,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
    redis_client: aioredis.Redis | None = None,
) -> None:
    bot = message.bot
    chat_id, val = parse_chat_id_and_arg(command.args)

    if (
        chat_id is None
        or val is None
        or val.lower() not in ("true", "false", "1", "0", "on", "off", "enable", "disable")
    ):
        await safe_send_message(
            bot,
            message.chat.id,
            "⚠️ 参数格式错误。\n使用方法：`/set_active <chat_id> <true|false>`\n例如：`/set_active -1001234567890 true`",
            reply_to_message_id=message.message_id,
        )
        return

    is_active = val.lower() in ("true", "1", "on", "enable")
    r = redis_client or get_redis_client()
    repo = chat_repo or default_chat_repo

    await repo.update_is_active(session, chat_id=chat_id, is_active=is_active)
    await session.commit()
    await r.set(f"tg:chat:{chat_id}:is_active", "1" if is_active else "0")

    status_str = "🟢 已启用 (活跃)" if is_active else "🔴 已停用 (暂停入库与问答)"
    await safe_send_message(
        bot,
        message.chat.id,
        f"✅ 已成功将群组 `{chat_id}` 的状态更新为：{status_str}",
        reply_to_message_id=message.message_id,
    )


@admin_router.message(Command("timezone"), SuperAdminFilter())
async def cmd_timezone(
    message: Message,
    command: CommandObject,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
) -> None:
    bot = message.bot
    chat_id, tz_str = parse_chat_id_and_arg(command.args)

    if chat_id is None or not tz_str:
        await safe_send_message(
            bot,
            message.chat.id,
            "⚠️ 参数格式错误。\n使用方法：`/timezone <chat_id> <时区>`\n例如：`/timezone -1001234567890 Asia/Shanghai`",
            reply_to_message_id=message.message_id,
        )
        return

    try:
        ZoneInfo(tz_str)
    except ZoneInfoNotFoundError:
        await safe_send_message(
            bot,
            message.chat.id,
            f"❌ 无效的时区名称: `{tz_str}`。常见示例：`Asia/Shanghai`、`UTC`、`America/New_York`",
            reply_to_message_id=message.message_id,
        )
        return

    repo = chat_repo or default_chat_repo
    await repo.update_timezone(session, chat_id=chat_id, timezone=tz_str)
    await session.commit()

    await safe_send_message(
        bot,
        message.chat.id,
        f"✅ 已成功将群组 `{chat_id}` 的时区更新为：`{tz_str}`",
        reply_to_message_id=message.message_id,
    )


@admin_router.message(Command("set_prompt"), SuperAdminFilter())
async def cmd_set_prompt(
    message: Message,
    command: CommandObject,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
) -> None:
    bot = message.bot
    chat_id, new_prompt = parse_chat_id_and_arg(command.args)

    if chat_id is None:
        await safe_send_message(
            bot,
            message.chat.id,
            "⚠️ 参数格式错误。\n使用方法：`/set_prompt <chat_id> [人设文本]`\n若不填写人设文本，则清除自定义人设并恢复默认。\n例如：`/set_prompt -1001234567890 你是一个专业的助手`",
            reply_to_message_id=message.message_id,
        )
        return

    repo = chat_repo or default_chat_repo

    if not new_prompt:
        await repo.update_system_prompt(session, chat_id=chat_id, system_prompt=None)
        await session.commit()
        await safe_send_message(
            bot,
            message.chat.id,
            f"✅ 已清除群组 `{chat_id}` 的自定义人设提示词，恢复默认系统设定。",
            reply_to_message_id=message.message_id,
        )
        return

    await repo.update_system_prompt(session, chat_id=chat_id, system_prompt=new_prompt)
    await session.commit()
    await safe_send_message(
        bot,
        message.chat.id,
        f"✅ 已成功更新群组 `{chat_id}` 的自定义人设：\n\n> {new_prompt}",
        reply_to_message_id=message.message_id,
    )


@admin_router.message(Command("set_source"), SuperAdminFilter())
async def cmd_set_source(
    message: Message,
    command: CommandObject,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
    redis_client: aioredis.Redis | None = None,
) -> None:
    bot = message.bot
    chat_id, source_str = parse_chat_id_and_arg(command.args)

    if chat_id is None or not source_str or source_str.lower() not in ("bot", "userbot"):
        await safe_send_message(
            bot,
            message.chat.id,
            "⚠️ 参数格式错误。\n使用方法：`/set_source <chat_id> <bot|userbot>`\n例如：`/set_source -1001234567890 userbot`",
            reply_to_message_id=message.message_id,
        )
        return

    source = source_str.lower()
    repo = chat_repo or default_chat_repo
    await repo.update_ingestion_source(session, chat_id=chat_id, source=source)
    await session.commit()

    r = redis_client or get_redis_client()
    await r.set(f"tg:chat:{chat_id}:source", source)

    await safe_send_message(
        bot,
        message.chat.id,
        f"✅ 群组 `{chat_id}` 的消息导入源已切换为：`{source}`\n"
        f"（若为 `userbot`，将由 Telethon MTProto 旁路捕获包含其他机器人在内的全量发言）",
        reply_to_message_id=message.message_id,
    )


@admin_router.message(Command("stats"), SuperAdminFilter())
async def cmd_stats(
    message: Message,
    command: CommandObject,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
) -> None:
    bot = message.bot
    chat_id, _ = parse_chat_id_and_arg(command.args)

    if chat_id is None:
        await safe_send_message(
            bot,
            message.chat.id,
            "⚠️ 参数格式错误。\n使用方法：`/stats <chat_id>`\n例如：`/stats -1001234567890`",
            reply_to_message_id=message.message_id,
        )
        return

    repo = chat_repo or default_chat_repo
    stats = await repo.get_chat_stats(session, chat_id)
    chat_rec = stats.get("chat")
    msg_count = stats.get("message_count", 0)
    chunk_count = stats.get("chunk_count", 0)

    tz_str = chat_rec.timezone if chat_rec else "Asia/Shanghai"
    source = chat_rec.ingestion_source if chat_rec else "bot"
    is_active = chat_rec.is_active if chat_rec else False
    has_custom_prompt = bool(chat_rec and chat_rec.system_prompt)

    stats_text = (
        f"📊 **群组记忆统计 (`{chat_id}`)**\n\n"
        f"- **群组标题**：{chat_rec.title if chat_rec else '未知群组'}\n"
        f"- **运行状态**：{'🟢 已启用' if is_active else '🔴 未启用'}\n"
        f"- **当前时区**：`{tz_str}`\n"
        f"- **导入来源**：`{source}`\n"
        f"- **自定义人设**：{'已启用' if has_custom_prompt else '未设置 (使用默认)'}\n"
        f"- **已记忆消息总数**：`{msg_count}` 条\n"
        f"- **长期分块记忆数**：`{chunk_count}` 块"
    )
    await safe_send_message(bot, message.chat.id, stats_text, reply_to_message_id=message.message_id)


@admin_router.message(Command("set_proactive"), SuperAdminFilter())
async def cmd_set_proactive(
    message: Message,
    command: CommandObject,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
    redis_client: aioredis.Redis | None = None,
) -> None:
    """开启/关闭群组主动讨论功能并配置模式"""
    bot = message.bot
    chat_id, arg = parse_chat_id_and_arg(command.args)

    if chat_id is None or not arg:
        await safe_send_message(
            bot,
            message.chat.id,
            "⚠️ 参数格式错误。\n"
            "使用方法：`/set_proactive <chat_id> <on|off> [all|utility_only|banter_only]`\n"
            "例如：`/set_proactive -1001234567890 on all`",
            reply_to_message_id=message.message_id,
        )
        return

    parts = arg.split(maxsplit=1)
    status_str = parts[0].lower()
    if status_str not in ("on", "off", "true", "false", "1", "0"):
        await safe_send_message(
            bot,
            message.chat.id,
            "⚠️ 状态参数无效，仅支持 `on` 或 `off`。",
            reply_to_message_id=message.message_id,
        )
        return

    enabled = status_str in ("on", "true", "1")
    mode = "all"
    if len(parts) > 1:
        req_mode = parts[1].lower()
        if req_mode in ("all", "utility_only", "banter_only"):
            mode = req_mode

    r = redis_client or get_redis_client()
    repo = chat_repo or default_chat_repo

    # 若为主动开启 (enabled=True)，自动解除惩罚静默并重置负反馈记录，让群组恢复健康就绪状态
    if enabled:
        state_mgr = ProactiveStateManager(r)
        await state_mgr.clear_penalty_and_negative_feedbacks(chat_id)
        await repo.reset_negative_feedback(session, chat_id)

    await set_chat_proactive_config(
        r,
        session,
        chat_id=chat_id,
        chat_repo=repo,
        proactive_enabled=enabled,
        proactive_mode=mode,
    )
    await session.commit()

    state_desc = "🟢 开启" if enabled else "🔴 关闭"
    await safe_send_message(
        bot,
        message.chat.id,
        f"✅ 已成功更新群组 `{chat_id}` 的主动讨论配置：\n"
        f"- **状态**：{state_desc}\n"
        f"- **工作模式**：`{mode}`\n\n"
        f"提示：可发送 `/proactive_stats {chat_id}` 查看详细状态与频控。",
        reply_to_message_id=message.message_id,
    )


@admin_router.message(Command("proactive_config"), SuperAdminFilter())
async def cmd_proactive_config(
    message: Message,
    command: CommandObject,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
    redis_client: aioredis.Redis | None = None,
) -> None:
    """自定义群组主动讨论的冷却时间与免打扰时段"""
    bot = message.bot
    chat_id, extra = parse_chat_id_and_arg(command.args)

    if chat_id is None or not extra:
        await safe_send_message(
            bot,
            message.chat.id,
            "⚠️ 参数格式错误。\n"
            "使用方法：`/proactive_config <chat_id> key=value [key=value...]`\n"
            "支持的配置项：\n"
            "- `cooldown_utility=<秒数>` (如 1800)\n"
            "- `cooldown_banter=<秒数>` (如 7200)\n"
            "- `min_message_gap=<条数>` (两次发言间隔真人消息数，如 15)\n"
            "- `max_daily_banter=<次数>` (每日幽默插话上限，如 3)\n"
            "- `quiet_hours=<HH:MM-HH:MM>` (如 01:00-08:00)\n"
            "例如：`/proactive_config -1001234567890 min_message_gap=20 max_daily_banter=5`",
            reply_to_message_id=message.message_id,
        )
        return

    repo = chat_repo or default_chat_repo
    chat = await repo.get_chat(session, chat_id)
    if not chat:
        await safe_send_message(
            bot,
            message.chat.id,
            f"❌ 未找到群组 `{chat_id}` 的记录。",
            reply_to_message_id=message.message_id,
        )
        return

    update_kwargs = {}
    for item in extra.split():
        if "=" in item:
            k, v = item.split("=", 1)
            k = k.strip().lower()
            v = v.strip()
            if k in ("cooldown_utility", "proactive_cooldown_utility"):
                try:
                    update_kwargs["proactive_cooldown_utility"] = int(v)
                except ValueError:
                    pass
            elif k in ("cooldown_banter", "proactive_cooldown_banter"):
                try:
                    update_kwargs["proactive_cooldown_banter"] = int(v)
                except ValueError:
                    pass
            elif k in ("min_message_gap", "proactive_min_message_gap"):
                try:
                    update_kwargs["proactive_min_message_gap"] = int(v)
                except ValueError:
                    pass
            elif k in ("max_daily_banter", "proactive_max_daily_banter"):
                try:
                    update_kwargs["proactive_max_daily_banter"] = int(v)
                except ValueError:
                    pass
            elif k in ("quiet_hours", "proactive_quiet_hours"):
                update_kwargs["proactive_quiet_hours"] = v
            elif k in ("reset_negative", "reset_negative_feedback") and v.lower() in ("true", "1", "yes"):
                update_kwargs["proactive_negative_feedback_count"] = 0

    if not update_kwargs:
        await safe_send_message(
            bot,
            message.chat.id,
            "⚠️ 未识别到有效的配置项，请检查参数输入。",
            reply_to_message_id=message.message_id,
        )
        return

    r = redis_client or get_redis_client()
    if update_kwargs.get("proactive_negative_feedback_count") == 0:
        state_mgr = ProactiveStateManager(r)
        await state_mgr.clear_penalty_and_negative_feedbacks(chat_id)

    await set_chat_proactive_config(
        r, session, chat_id=chat_id, chat_repo=repo, **update_kwargs
    )
    await session.commit()

    detail_lines = "\n".join(f"- `{k}`: `{v}`" for k, v in update_kwargs.items())
    await safe_send_message(
        bot,
        message.chat.id,
        f"✅ 群组 `{chat_id}` 高级配置已更新：\n{detail_lines}",
        reply_to_message_id=message.message_id,
    )


@admin_router.message(Command("proactive_stats"), SuperAdminFilter())
async def cmd_proactive_stats(
    message: Message,
    command: CommandObject,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
    redis_client: aioredis.Redis | None = None,
) -> None:
    """查看群组主动讨论的详细状态与频控统计"""
    bot = message.bot
    chat_id, _ = parse_chat_id_and_arg(command.args)

    if chat_id is None:
        await safe_send_message(
            bot,
            message.chat.id,
            "⚠️ 请指定群组 ID。\n使用方法：`/proactive_stats <chat_id>`",
            reply_to_message_id=message.message_id,
        )
        return

    repo = chat_repo or default_chat_repo
    chat = await repo.get_chat(session, chat_id)
    if not chat:
        await safe_send_message(
            bot,
            message.chat.id,
            f"❌ 未找到群组 `{chat_id}` 的记录。",
            reply_to_message_id=message.message_id,
        )
        return

    r = redis_client or get_redis_client()
    state_mgr = ProactiveStateManager(r)

    is_penalty = await state_mgr.is_in_penalty(chat_id)
    in_cooldown_utility, remain_utility = await state_mgr.is_in_cooldown(
        chat_id, "utility", chat.proactive_cooldown_utility
    )
    in_cooldown_banter, remain_banter = await state_mgr.is_in_cooldown(
        chat_id, "banter", chat.proactive_cooldown_banter
    )
    msg_counter = int(await r.get(f"tg:proactive:msg_counter:{chat_id}") or 0)
    velocity_msgs, velocity_users = await state_mgr.get_recent_velocity_stats(
        chat_id, window_seconds=120
    )

    utility_status = f"⏳冷却中 (剩余 {remain_utility}s)" if in_cooldown_utility else "✅就绪"
    banter_status = f"⏳冷却中 (剩余 {remain_banter}s)" if in_cooldown_banter else "✅就绪"

    stats_text = (
        f"📊 **群组 `{chat_id}` 主动讨论状态报告**\n\n"
        f"🏷 **群组名称**：{chat.title}\n"
        f"🔘 **主动讨论开关**：{'🟢 开启' if chat.proactive_enabled else '🔴 关闭'}\n"
        f"🎭 **介入模式**：`{chat.proactive_mode}`\n"
        f"⏱ **实用冷却时间**：{chat.proactive_cooldown_utility}s ({utility_status})\n"
        f"🃏 **幽默冷却时间**：{chat.proactive_cooldown_banter}s ({banter_status})\n"
        f"📏 **发言间隔门槛**：至少 {chat.proactive_min_message_gap} 条真人发言\n"
        f"🎯 **每日幽默上限**：最多 {chat.proactive_max_daily_banter} 次 / 天\n"
        f"🌙 **免打扰时段**：`{chat.proactive_quiet_hours or '无'}`\n"
        f"🚨 **累计负反馈次数**：{chat.proactive_negative_feedback_count}\n"
        f"🚫 **静默惩罚状态**：{'⚠️ 处于惩罚静默中' if is_penalty else '正常'}\n\n"
        f"📈 **实时活跃度指标**：\n"
        f"- 自上次发言后真实消息：{msg_counter} 条 (当前门槛: {chat.proactive_min_message_gap} 条)\n"
        f"- 最近 2 分钟热度：{velocity_msgs} 条消息 / {velocity_users} 位群友"
    )
    await safe_send_message(bot, message.chat.id, stats_text, reply_to_message_id=message.message_id)


def _build_proxy_chat_keyboard(chats: list) -> InlineKeyboardMarkup:
    """构建用于选择代理群组的内联键盘"""
    buttons = []
    for c in chats:
        status_icon = "🟢" if c.is_active else "🔴"
        btn_text = f"{status_icon} {c.title or f'Chat {c.chat_id}'}"
        buttons.append([InlineKeyboardButton(text=btn_text, callback_data=f"proxy_chat:{c.chat_id}")])
    buttons.append([InlineKeyboardButton(text="❌ 取消", callback_data="proxy_cancel")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


@admin_router.message(Command("chat"), SuperAdminFilter(), F.chat.type == "private")
async def cmd_proxy_chat(
    message: Message,
    command: CommandObject,
    state: FSMContext,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
) -> None:
    """在私聊中发起指定群组的代理问答会话（基于 FSM 有限状态机）"""
    bot = message.bot
    repo = chat_repo or default_chat_repo
    chat_id, _ = parse_chat_id_and_arg(command.args)

    if chat_id is not None:
        chat_rec = await repo.get_chat(session, chat_id)
        if not chat_rec:
            await safe_send_message(
                bot,
                message.chat.id,
                f"❌ 未找到群组 `{chat_id}` 的记录。请先发送 `/chats` 查看已接入的群组列表。",
                reply_to_message_id=message.message_id,
            )
            return

        await state.set_state(AdminProxyChatState.chatting)
        await state.update_data(
            target_chat_id=chat_rec.chat_id,
            target_chat_title=chat_rec.title or f"Chat {chat_rec.chat_id}",
            timezone=chat_rec.timezone or "Asia/Shanghai",
            custom_prompt=chat_rec.system_prompt,
        )

        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="❌ 退出会话", callback_data="proxy_exit"),
                    InlineKeyboardButton(text="🔄 切换群组", callback_data="proxy_switch"),
                ]
            ]
        )
        await safe_send_message(
            bot,
            message.chat.id,
            f"🟢 **已进入【{chat_rec.title}】的代理会话模式！**\n\n"
            f"- **目标群 ID**：`{chat_rec.chat_id}`\n"
            f"- **群组时区**：`{chat_rec.timezone}`\n"
            f"- **自定义人设**：{'已生效' if chat_rec.system_prompt else '默认'}\n\n"
            f"💬 接下来您在此私聊中发送的任何文字，都将直接调取该群的历史记忆与人设进行问答（绝对不会打扰真实群聊）。\n\n"
            f"👉 发送 `/exit` 或点击下方按钮随时退出。",
            reply_to_message_id=message.message_id,
        )
        await bot.send_message(
            chat_id=message.chat.id,
            text="快捷操作面板：",
            reply_markup=kb,
        )
        return

    # 未指定具体 chat_id 时，列出所有群组供管理员选择
    chats = await repo.list_all_chats(session)
    if not chats:
        await safe_send_message(
            bot,
            message.chat.id,
            "⚠️ 当前数据库中尚无任何群组记录。请先将 Bot 添加到目标群组中。",
            reply_to_message_id=message.message_id,
        )
        return

    kb = _build_proxy_chat_keyboard(chats)
    await bot.send_message(
        chat_id=message.chat.id,
        text="👑 **请选择您要进入对话上下文的目标群组：**",
        reply_markup=kb,
    )


@admin_router.callback_query(F.data.startswith("proxy_chat:"), SuperAdminFilter())
async def cb_select_proxy_chat(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
) -> None:
    """响应内联按钮点击，进入指定群组的代理会话状态"""
    try:
        target_chat_id = int(callback.data.split(":")[1])
    except (ValueError, IndexError):
        await callback.answer("参数解析失败", show_alert=True)
        return

    repo = chat_repo or default_chat_repo
    chat_rec = await repo.get_chat(session, target_chat_id)
    if not chat_rec:
        await callback.answer("未找到该群组记录", show_alert=True)
        return

    await state.set_state(AdminProxyChatState.chatting)
    await state.update_data(
        target_chat_id=chat_rec.chat_id,
        target_chat_title=chat_rec.title or f"Chat {chat_rec.chat_id}",
        timezone=chat_rec.timezone or "Asia/Shanghai",
        custom_prompt=chat_rec.system_prompt,
    )

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="❌ 退出会话", callback_data="proxy_exit"),
                InlineKeyboardButton(text="🔄 切换群组", callback_data="proxy_switch"),
            ]
        ]
    )

    confirm_text = (
        f"🟢 **已进入【{chat_rec.title}】的代理会话模式！**\n\n"
        f"- **目标群 ID**：`{chat_rec.chat_id}`\n"
        f"- **群组时区**：`{chat_rec.timezone}`\n"
        f"- **自定义人设**：{'已生效' if chat_rec.system_prompt else '默认'}\n\n"
        f"💬 接下来您在此私聊中发送的任何文字，都将直接调取该群的历史记忆与人设进行问答。\n\n"
        f"👉 发送 `/exit` 或点击下方按钮随时退出。"
    )
    if callback.message:
        await callback.message.edit_text(confirm_text, reply_markup=kb)
    await callback.answer(f"已切换至 {chat_rec.title}")


@admin_router.callback_query(F.data == "proxy_exit", SuperAdminFilter())
async def cb_exit_proxy_chat(
    callback: CallbackQuery,
    state: FSMContext,
) -> None:
    """通过按钮退出代理会话模式"""
    data = await state.get_data()
    title = data.get("target_chat_title", "群组")
    await state.clear()
    if callback.message:
        await callback.message.edit_text(f"🔴 已退出【{title}】的代理会话模式，恢复管理员普通控制台。")
    await callback.answer("已退出会话模式")


@admin_router.callback_query(F.data == "proxy_switch", SuperAdminFilter())
async def cb_switch_proxy_chat(
    callback: CallbackQuery,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
) -> None:
    """重新展示群组列表供管理员切换"""
    repo = chat_repo or default_chat_repo
    chats = await repo.list_all_chats(session)
    if not chats:
        await callback.answer("无可用群组", show_alert=True)
        return
    kb = _build_proxy_chat_keyboard(chats)
    if callback.message:
        await callback.message.edit_text("👑 **请选择要切换进入的目标群组：**", reply_markup=kb)
    await callback.answer()


@admin_router.callback_query(F.data == "proxy_cancel", SuperAdminFilter())
async def cb_cancel_proxy_chat(callback: CallbackQuery) -> None:
    """取消群组选择"""
    if callback.message:
        await callback.message.edit_text("已取消选择。")
    await callback.answer()


@admin_router.message(Command("exit"), SuperAdminFilter(), F.chat.type == "private")
async def cmd_exit_proxy(
    message: Message,
    state: FSMContext,
) -> None:
    """通过 /exit 命令退出群组代理对话模式"""
    bot = message.bot
    current_state = await state.get_state()
    if current_state != AdminProxyChatState.chatting:
        await safe_send_message(
            bot,
            message.chat.id,
            "ℹ️ 您当前未处于任何群组的代理会话模式中。\n发送 `/chat` 可选择目标群组进入会话。",
            reply_to_message_id=message.message_id,
        )
        return

    data = await state.get_data()
    title = data.get("target_chat_title", "群组")
    await state.clear()
    await safe_send_message(
        bot,
        message.chat.id,
        f"🔴 已退出【{title}】的代理会话模式，恢复超级管理员控制台。",
        reply_to_message_id=message.message_id,
    )


@admin_router.message(
    AdminProxyChatState.chatting,
    SuperAdminFilter(),
    F.chat.type == "private",
    F.text,
    ~F.text.startswith("/"),
)
async def handle_proxy_chat_message(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
    agent_service: AgentService | None = None,
    memory_service: MemoryService | None = None,
) -> None:
    """处于群组代理状态下，将管理员在私聊的发言代入目标群组执行问答，并严格将结果发回私聊"""
    bot = message.bot
    data = await state.get_data()
    target_chat_id = data.get("target_chat_id")
    target_chat_title = data.get("target_chat_title", "群聊")
    timezone_str = data.get("timezone", "Asia/Shanghai")
    custom_system_prompt = data.get("custom_prompt")

    if not target_chat_id:
        await state.clear()
        await safe_send_message(
            bot,
            message.chat.id,
            "⚠️ 会话状态已失效，已退出代理模式。请重新发送 `/chat` 选择群组。",
            reply_to_message_id=message.message_id,
        )
        return

    mem_svc = memory_service or MemoryService()
    agt_svc = agent_service or AgentService()

    # 1. 获取目标群的记忆流水
    recent_context = await mem_svc.build_working_memory(
        session=session,
        chat_id=target_chat_id,
        timezone_str=timezone_str,
    )

    # 2. 启动私聊 Typing 动画保活
    typing_task = asyncio.create_task(_keep_typing_alive(bot, message.chat.id))

    sender = message.from_user
    sender_name = (sender.full_name or sender.username or "Admin") if sender else "Admin"

    bot_info = await bot.get_me()
    bot_name = bot_info.full_name or bot_info.username or "Memoflow"

    try:
        reply_content = await agt_svc.chat(
            session=session,
            chat_id=target_chat_id,
            chat_title=target_chat_title,
            timezone_str=timezone_str,
            user_query=message.text,
            recent_context=recent_context,
            custom_system_prompt=custom_system_prompt,
            sender_name=sender_name,
            bot_name=bot_name,
        )

        reply_content = resolve_telegram_message_links(
            text=reply_content,
            chat_id=target_chat_id,
        )

        # 3. 严格发回管理员私聊窗口，绝不打扰真实群聊
        await safe_send_message(
            bot=bot,
            chat_id=message.chat.id,
            text=reply_content,
            reply_to_message_id=message.message_id,
            parse_mode="HTML",
        )
    finally:
        typing_task.cancel()
        try:
            await typing_task
        except asyncio.CancelledError:
            pass


@admin_router.message(F.chat.type == "private")
async def fallback_private(message: Message) -> None:
    bot = message.bot
    text = (
        "👋 您好！我是 **Memoflow** 群聊时空记忆智能体。\n\n"
        "💡 请将我添加到群组中并在群聊中使用。\n"
        "⚠️ 私聊管理功能仅对超级管理员开放。"
    )
    await safe_send_message(bot, message.chat.id, text, reply_to_message_id=message.message_id)
