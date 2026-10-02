"""超级管理员控制台：内联键盘交互面板。

所有群组配置操作均通过三层内联菜单完成，无需手打命令：

    /start（控制台首页）
      └─ 📋 群组管理 → 群组列表 → 群组设置面板
      │     ├─ 运行开关 / 导入源切换（一键 toggle）
      │     ├─ 时区（预设选择 / 自定义输入）
      │     ├─ 人设（文本输入 / 一键清除）
      │     ├─ 主动讨论开关 / 模式选择 / 高级配置（文本输入）
      │     └─ 记忆统计 / 主动讨论统计（面板内查看）
      └─ 💬 代理对话 → 选择群组进入 FSM 代理问答

文本输入类操作使用 ``AdminPanelInputState`` FSM 管理：
进入输入状态前会清理残留状态；输入成功或发送 /cancel 后必定
``state.clear()``，避免状态泄漏污染后续交互。
"""

import asyncio
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import redis.asyncio as aioredis
from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from sqlalchemy.ext.asyncio import AsyncSession

from src.bot.filters.admin import SuperAdminFilter
from src.bot.states import AdminPanelInputState, AdminProxyChatState
from src.bot.utils.chat_status import set_chat_proactive_config
from src.bot.utils.sender import (
    markdown_to_telegram_html,
    resolve_telegram_message_links,
    safe_send_message,
)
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

# ---------------------------------------------------------------------------
# 面板常量
# ---------------------------------------------------------------------------

TZ_PRESETS = [
    "Asia/Shanghai",
    "UTC",
    "America/New_York",
    "Europe/London",
    "Asia/Tokyo",
]

PROACTIVE_MODES = {
    "all": "全部介入",
    "utility_only": "仅实用",
    "banter_only": "仅闲聊",
}

# 高级配置项：面板键名 -> (数据库字段名, 显示名, 输入提示)
ADVANCED_CONFIG_ITEMS: dict[str, tuple[str, str, str]] = {
    "cooldown_utility": (
        "proactive_cooldown_utility",
        "实用冷却",
        "请输入实用冷却秒数（整数，如 1800）",
    ),
    "cooldown_banter": (
        "proactive_cooldown_banter",
        "幽默冷却",
        "请输入幽默冷却秒数（整数，如 7200）",
    ),
    "min_message_gap": (
        "proactive_min_message_gap",
        "发言间隔",
        "请输入两次发言至少间隔的真人消息数（整数，如 20）",
    ),
    "max_daily_banter": (
        "proactive_max_daily_banter",
        "每日幽默上限",
        "请输入每日幽默插话上限次数（整数，如 3）",
    ),
    "quiet_hours": (
        "proactive_quiet_hours",
        "免打扰时段",
        "请输入免打扰时段 `HH:MM-HH:MM`（如 01:00-08:00），发送 “无” 则清除",
    ),
}

QUIET_HOURS_RE = re.compile(r"^\d{2}:\d{2}-\d{2}:\d{2}$")


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------


async def _keep_typing_alive(bot, chat_id: int) -> None:
    """每 4 秒向 Telegram 发送一次 typing 状态以维持客户端界面的输入状态动画"""
    try:
        while True:
            await bot.send_chat_action(chat_id=chat_id, action="typing")
            await asyncio.sleep(4.0)
    except asyncio.CancelledError:
        pass


def _parse_cb_chat_id(data: str, index: int = 2) -> int | None:
    """从 `adm:xxx:{chat_id}...` 回调数据中解析群组 ID"""
    try:
        return int(data.split(":")[index])
    except (ValueError, IndexError):
        return None


async def _edit_panel(
    callback: CallbackQuery,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    """在回调来源消息上原地刷新面板文本（Markdown 转 HTML）。

    若回调已无附带消息（如消息被删），则降级为发送一条新消息。
    """
    html_text = markdown_to_telegram_html(text)
    if callback.message:
        try:
            await callback.message.edit_text(
                html_text, parse_mode="HTML", reply_markup=reply_markup
            )
            return
        except Exception:
            pass
    await callback.bot.send_message(
        chat_id=callback.from_user.id,
        text=html_text,
        parse_mode="HTML",
        reply_markup=reply_markup,
    )


async def _get_chat_or_alert(
    callback: CallbackQuery,
    session: AsyncSession,
    chat_id: int,
    repo: ChatRepository,
):
    """获取群组记录；不存在时弹提示并返回 None"""
    chat = await repo.get_chat(session, chat_id)
    if not chat:
        await callback.answer(f"未找到群组 {chat_id} 的记录", show_alert=True)
        return None
    return chat


# ---------------------------------------------------------------------------
# 面板渲染
# ---------------------------------------------------------------------------


def _build_root_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📋 群组管理", callback_data="adm:groups")],
            [InlineKeyboardButton(text="💬 代理对话", callback_data="adm:proxy")],
        ]
    )


def _render_root_text() -> str:
    return (
        "👑 **超级管理员控制台 (Memoflow)**\n\n"
        "欢迎回来，所有群组配置均可通过下方按钮完成，无需手打命令。\n\n"
        "📋 **群组管理**：查看群组列表并进入设置面板\n"
        "💬 **代理对话**：选择群组，在私聊中代入其记忆问答\n\n"
        "💡 文本输入过程中可随时发送 /cancel 取消。"
    )


def _build_groups_keyboard(chats: list) -> InlineKeyboardMarkup:
    buttons = []
    for c in chats:
        status_icon = "🟢" if c.is_active else "🔴"
        btn_text = f"{status_icon} {c.title or f'Chat {c.chat_id}'}"
        buttons.append([InlineKeyboardButton(text=btn_text, callback_data=f"adm:menu:{c.chat_id}")])
    buttons.append([InlineKeyboardButton(text="🔙 返回控制台", callback_data="adm:root")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def _render_chat_menu_text(chat) -> str:
    active_tag = "🟢 已启用" if chat.is_active else "🔴 未启用"
    prompt_tag = "已自定义" if chat.system_prompt else "默认"
    proactive_tag = (
        f"🟢 开启（{PROACTIVE_MODES.get(chat.proactive_mode, chat.proactive_mode)}）"
        if chat.proactive_enabled
        else "🔴 关闭"
    )
    return (
        "⚙️ **群组设置**\n\n"
        f"**{chat.title or '未知群组'}** (`{chat.chat_id}`)\n\n"
        f"- 运行状态：{active_tag}\n"
        f"- 时区：`{chat.timezone}`\n"
        f"- 导入源：`{chat.ingestion_source}`\n"
        f"- 人设：{prompt_tag}\n"
        f"- 主动讨论：{proactive_tag}"
    )


def _build_chat_menu_keyboard(chat) -> InlineKeyboardMarkup:
    cid = chat.chat_id
    active_btn = "🟢 已启用（点击停用）" if chat.is_active else "🔴 已停用（点击启用）"
    source_btn = f"🤖 导入源：{chat.ingestion_source}（点击切换）"
    pro_btn = (
        "💬 主动讨论：已开启（点击关闭）"
        if chat.proactive_enabled
        else "💬 主动讨论：已关闭（点击开启）"
    )
    mode_row = [
        InlineKeyboardButton(
            text=f"{'✅ ' if chat.proactive_mode == m else ''}{label}",
            callback_data=f"adm:pmode:{cid}:{m}",
        )
        for m, label in PROACTIVE_MODES.items()
    ]
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=active_btn, callback_data=f"adm:toggle_active:{cid}")],
            [
                InlineKeyboardButton(
                    text=f"🌍 时区：{chat.timezone}", callback_data=f"adm:tzmenu:{cid}"
                )
            ],
            [InlineKeyboardButton(text=source_btn, callback_data=f"adm:toggle_source:{cid}")],
            [
                InlineKeyboardButton(text="✏️ 设置人设", callback_data=f"adm:prompt:{cid}"),
                InlineKeyboardButton(text="🗑️ 清除人设", callback_data=f"adm:prompt_clear:{cid}"),
            ],
            [InlineKeyboardButton(text=pro_btn, callback_data=f"adm:pro_toggle:{cid}")],
            mode_row,
            [InlineKeyboardButton(text="🔧 高级配置", callback_data=f"adm:cfgmenu:{cid}")],
            [
                InlineKeyboardButton(text="📊 记忆统计", callback_data=f"adm:stats:{cid}"),
                InlineKeyboardButton(text="📈 主动统计", callback_data=f"adm:pstats:{cid}"),
            ],
            [InlineKeyboardButton(text="🔙 返回群组列表", callback_data="adm:groups")],
        ]
    )


def _build_tzmenu_keyboard(chat_id: int) -> InlineKeyboardMarkup:
    buttons = [
        [InlineKeyboardButton(text=tz, callback_data=f"adm:settz:{chat_id}:{tz}")]
        for tz in TZ_PRESETS
    ]
    buttons.append(
        [InlineKeyboardButton(text="✏️ 自定义输入…", callback_data=f"adm:tzcustom:{chat_id}")]
    )
    buttons.append([InlineKeyboardButton(text="🔙 返回设置", callback_data=f"adm:menu:{chat_id}")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def _build_cfgmenu_keyboard(chat, chat_id: int) -> InlineKeyboardMarkup:
    buttons = []
    for key, (db_field, label, _hint) in ADVANCED_CONFIG_ITEMS.items():
        current = getattr(chat, db_field, None)
        buttons.append(
            [
                InlineKeyboardButton(
                    text=f"{label}：{current if current is not None else '未设置'}",
                    callback_data=f"adm:cfg:{chat_id}:{key}",
                )
            ]
        )
    buttons.append(
        [InlineKeyboardButton(text="🧹 重置负反馈计数", callback_data=f"adm:reset_neg:{chat_id}")]
    )
    buttons.append([InlineKeyboardButton(text="🔙 返回设置", callback_data=f"adm:menu:{chat_id}")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


async def _refresh_chat_menu(
    callback: CallbackQuery,
    session: AsyncSession,
    chat_id: int,
    repo: ChatRepository,
) -> None:
    """操作完成后原地刷新群组设置面板"""
    chat = await _get_chat_or_alert(callback, session, chat_id, repo)
    if not chat:
        return
    await _edit_panel(callback, _render_chat_menu_text(chat), _build_chat_menu_keyboard(chat))


# ---------------------------------------------------------------------------
# 入口：/start 控制台面板
# ---------------------------------------------------------------------------


@admin_router.message(Command("start"), SuperAdminFilter())
async def cmd_admin_start(message: Message) -> None:
    bot = message.bot
    await safe_send_message(bot, message.chat.id, _render_root_text())
    await bot.send_message(
        chat_id=message.chat.id,
        text="👇 请选择操作：",
        reply_markup=_build_root_keyboard(),
    )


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


@admin_router.message(Command("cancel"), SuperAdminFilter(), F.chat.type == "private")
async def cmd_cancel_input(message: Message, state: FSMContext) -> None:
    """取消任何进行中的面板文本输入 / 代理会话，回到干净状态"""
    bot = message.bot
    current = await state.get_state()
    await state.clear()
    if current:
        await safe_send_message(
            bot,
            message.chat.id,
            "✅ 已取消当前操作，状态已重置。",
            reply_to_message_id=message.message_id,
        )
    else:
        await safe_send_message(
            bot,
            message.chat.id,
            "ℹ️ 当前没有进行中的操作。",
            reply_to_message_id=message.message_id,
        )


# ---------------------------------------------------------------------------
# 控制台首页 / 群组列表
# ---------------------------------------------------------------------------


@admin_router.callback_query(F.data == "adm:root", SuperAdminFilter())
async def cb_panel_root(callback: CallbackQuery, state: FSMContext) -> None:
    """回到控制台首页；顺带清理可能残留的文本输入状态"""
    await state.clear()
    await _edit_panel(callback, _render_root_text(), _build_root_keyboard())
    await callback.answer()


@admin_router.callback_query(F.data == "adm:groups", SuperAdminFilter())
async def cb_panel_groups(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
) -> None:
    await state.clear()
    repo = chat_repo or default_chat_repo
    chats = await repo.list_all_chats(session)
    if not chats:
        await _edit_panel(
            callback,
            "📋 当前暂无任何已记录的群组。\n\n请先将 Bot 添加到目标群组中。",
            InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="🔙 返回控制台", callback_data="adm:root")]
                ]
            ),
        )
        await callback.answer()
        return
    await _edit_panel(
        callback,
        "📋 **已托管群组列表**\n\n点击进入群组设置面板：",
        _build_groups_keyboard(chats),
    )
    await callback.answer()


@admin_router.callback_query(F.data == "adm:proxy", SuperAdminFilter())
async def cb_panel_proxy_entry(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
) -> None:
    """控制台上的代理对话入口：复用群组选择键盘"""
    await state.clear()
    repo = chat_repo or default_chat_repo
    chats = await repo.list_all_chats(session)
    if not chats:
        await callback.answer("暂无可用群组，请先将 Bot 添加到目标群组", show_alert=True)
        return
    await _edit_panel(
        callback,
        "💬 **请选择要进入对话上下文的目标群组：**",
        _build_proxy_chat_keyboard(chats),
    )
    await callback.answer()


# ---------------------------------------------------------------------------
# 群组设置面板
# ---------------------------------------------------------------------------


@admin_router.callback_query(F.data.startswith("adm:menu:"), SuperAdminFilter())
async def cb_chat_menu(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
) -> None:
    await state.clear()
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer("参数解析失败", show_alert=True)
        return
    repo = chat_repo or default_chat_repo
    await _refresh_chat_menu(callback, session, chat_id, repo)
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:toggle_active:"), SuperAdminFilter())
async def cb_toggle_active(
    callback: CallbackQuery,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
    redis_client: aioredis.Redis | None = None,
) -> None:
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer("参数解析失败", show_alert=True)
        return
    repo = chat_repo or default_chat_repo
    chat = await _get_chat_or_alert(callback, session, chat_id, repo)
    if not chat:
        return

    new_active = not chat.is_active
    r = redis_client or get_redis_client()
    await repo.update_is_active(session, chat_id=chat_id, is_active=new_active)
    await session.commit()
    await r.set(f"tg:chat:{chat_id}:is_active", "1" if new_active else "0")

    await callback.answer("🟢 已启用" if new_active else "🔴 已停用")
    await _refresh_chat_menu(callback, session, chat_id, repo)


@admin_router.callback_query(F.data.startswith("adm:toggle_source:"), SuperAdminFilter())
async def cb_toggle_source(
    callback: CallbackQuery,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
    redis_client: aioredis.Redis | None = None,
) -> None:
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer("参数解析失败", show_alert=True)
        return
    repo = chat_repo or default_chat_repo
    chat = await _get_chat_or_alert(callback, session, chat_id, repo)
    if not chat:
        return

    new_source = "userbot" if chat.ingestion_source == "bot" else "bot"
    await repo.update_ingestion_source(session, chat_id=chat_id, source=new_source)
    await session.commit()
    r = redis_client or get_redis_client()
    await r.set(f"tg:chat:{chat_id}:source", new_source)

    await callback.answer(f"导入源已切换为 {new_source}")
    await _refresh_chat_menu(callback, session, chat_id, repo)


# ---------------------------------------------------------------------------
# 时区设置
# ---------------------------------------------------------------------------


@admin_router.callback_query(F.data.startswith("adm:tzmenu:"), SuperAdminFilter())
async def cb_timezone_menu(callback: CallbackQuery) -> None:
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer("参数解析失败", show_alert=True)
        return
    await _edit_panel(callback, "🌍 **请选择群组时区：**", _build_tzmenu_keyboard(chat_id))
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:settz:"), SuperAdminFilter())
async def cb_set_timezone(
    callback: CallbackQuery,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
) -> None:
    parts = callback.data.split(":", 3)
    chat_id = _parse_cb_chat_id(callback.data)
    tz_str = parts[3] if len(parts) > 3 else None
    if chat_id is None or not tz_str:
        await callback.answer("参数解析失败", show_alert=True)
        return
    try:
        ZoneInfo(tz_str)
    except ZoneInfoNotFoundError:
        await callback.answer(f"无效的时区名称: {tz_str}", show_alert=True)
        return

    repo = chat_repo or default_chat_repo
    chat = await _get_chat_or_alert(callback, session, chat_id, repo)
    if not chat:
        return
    await repo.update_timezone(session, chat_id=chat_id, timezone=tz_str)
    await session.commit()
    await callback.answer(f"时区已更新为 {tz_str}")
    await _refresh_chat_menu(callback, session, chat_id, repo)


@admin_router.callback_query(F.data.startswith("adm:tzcustom:"), SuperAdminFilter())
async def cb_timezone_custom(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
) -> None:
    """进入自定义时区文本输入状态"""
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer("参数解析失败", show_alert=True)
        return
    repo = chat_repo or default_chat_repo
    chat = await _get_chat_or_alert(callback, session, chat_id, repo)
    if not chat:
        return

    await state.clear()
    await state.set_state(AdminPanelInputState.waiting_tz_custom)
    await state.update_data(panel_chat_id=chat_id)
    await _edit_panel(
        callback,
        f"🌍 **自定义时区**\n\n当前时区：`{chat.timezone}`\n\n"
        "请直接发送时区名称（如 `Asia/Shanghai`、`UTC`、`America/New_York`）。\n"
        "发送 /cancel 可取消。",
        InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="🔙 返回", callback_data=f"adm:tzmenu:{chat_id}")]
            ]
        ),
    )
    await callback.answer()


@admin_router.message(
    AdminPanelInputState.waiting_tz_custom,
    SuperAdminFilter(),
    F.chat.type == "private",
    F.text,
)
async def handle_custom_timezone_input(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
) -> None:
    bot = message.bot
    data = await state.get_data()
    chat_id = data.get("panel_chat_id")
    tz_str = (message.text or "").strip()

    if not chat_id:
        await state.clear()
        await safe_send_message(bot, message.chat.id, "⚠️ 输入状态已失效，请重新操作。")
        return

    try:
        ZoneInfo(tz_str)
    except ZoneInfoNotFoundError:
        await safe_send_message(
            bot,
            message.chat.id,
            f"❌ 无效的时区名称：`{tz_str}`。\n请重新发送有效时区，或发送 /cancel 取消。",
            reply_to_message_id=message.message_id,
        )
        return  # 保持在输入状态，允许重试

    repo = chat_repo or default_chat_repo
    await repo.update_timezone(session, chat_id=chat_id, timezone=tz_str)
    await session.commit()
    await state.clear()

    chat = await repo.get_chat(session, chat_id)
    await safe_send_message(
        bot, message.chat.id, f"✅ 群组 `{chat_id}` 的时区已更新为 `{tz_str}`。"
    )
    if chat:
        await bot.send_message(
            chat_id=message.chat.id,
            text=markdown_to_telegram_html(_render_chat_menu_text(chat)),
            parse_mode="HTML",
            reply_markup=_build_chat_menu_keyboard(chat),
        )


# ---------------------------------------------------------------------------
# 人设设置
# ---------------------------------------------------------------------------


@admin_router.callback_query(F.data.startswith("adm:prompt:"), SuperAdminFilter())
async def cb_prompt_input(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
) -> None:
    """进入人设文本输入状态"""
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer("参数解析失败", show_alert=True)
        return
    repo = chat_repo or default_chat_repo
    chat = await _get_chat_or_alert(callback, session, chat_id, repo)
    if not chat:
        return

    await state.clear()
    await state.set_state(AdminPanelInputState.waiting_prompt)
    await state.update_data(panel_chat_id=chat_id)
    current = (
        f"\n\n当前人设：\n> {chat.system_prompt}"
        if chat.system_prompt
        else "\n\n当前为默认人设（未自定义）。"
    )
    await _edit_panel(
        callback,
        f"✏️ **设置群组人设**{current}\n\n请直接发送新的人设文本。\n发送 /cancel 可取消。",
        InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="🔙 返回", callback_data=f"adm:menu:{chat_id}")]
            ]
        ),
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:prompt_clear:"), SuperAdminFilter())
async def cb_prompt_clear(
    callback: CallbackQuery,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
) -> None:
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer("参数解析失败", show_alert=True)
        return
    repo = chat_repo or default_chat_repo
    chat = await _get_chat_or_alert(callback, session, chat_id, repo)
    if not chat:
        return
    await repo.update_system_prompt(session, chat_id=chat_id, system_prompt=None)
    await session.commit()
    await callback.answer("已清除自定义人设，恢复默认")
    await _refresh_chat_menu(callback, session, chat_id, repo)


@admin_router.message(
    AdminPanelInputState.waiting_prompt,
    SuperAdminFilter(),
    F.chat.type == "private",
    F.text,
)
async def handle_prompt_input(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
) -> None:
    bot = message.bot
    data = await state.get_data()
    chat_id = data.get("panel_chat_id")
    new_prompt = (message.text or "").strip()

    if not chat_id:
        await state.clear()
        await safe_send_message(bot, message.chat.id, "⚠️ 输入状态已失效，请重新操作。")
        return
    if not new_prompt:
        await safe_send_message(
            bot,
            message.chat.id,
            "⚠️ 人设文本为空，请重新发送，或发送 /cancel 取消。",
            reply_to_message_id=message.message_id,
        )
        return  # 保持在输入状态，允许重试

    repo = chat_repo or default_chat_repo
    await repo.update_system_prompt(session, chat_id=chat_id, system_prompt=new_prompt)
    await session.commit()
    await state.clear()

    await safe_send_message(bot, message.chat.id, f"✅ 群组 `{chat_id}` 的人设已更新。")
    chat = await repo.get_chat(session, chat_id)
    if chat:
        await bot.send_message(
            chat_id=message.chat.id,
            text=markdown_to_telegram_html(_render_chat_menu_text(chat)),
            parse_mode="HTML",
            reply_markup=_build_chat_menu_keyboard(chat),
        )


# ---------------------------------------------------------------------------
# 主动讨论：开关 / 模式 / 高级配置
# ---------------------------------------------------------------------------


@admin_router.callback_query(F.data.startswith("adm:pro_toggle:"), SuperAdminFilter())
async def cb_proactive_toggle(
    callback: CallbackQuery,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
    redis_client: aioredis.Redis | None = None,
) -> None:
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer("参数解析失败", show_alert=True)
        return
    repo = chat_repo or default_chat_repo
    chat = await _get_chat_or_alert(callback, session, chat_id, repo)
    if not chat:
        return

    new_enabled = not chat.proactive_enabled
    r = redis_client or get_redis_client()

    # 重新开启时自动解除惩罚静默并重置负反馈，让群组恢复健康就绪状态
    if new_enabled:
        state_mgr = ProactiveStateManager(r)
        await state_mgr.clear_penalty_and_negative_feedbacks(chat_id)
        await repo.reset_negative_feedback(session, chat_id)

    await set_chat_proactive_config(
        r,
        session,
        chat_id=chat_id,
        chat_repo=repo,
        proactive_enabled=new_enabled,
        proactive_mode=chat.proactive_mode or "all",
    )
    await session.commit()

    await callback.answer("🟢 主动讨论已开启" if new_enabled else "🔴 主动讨论已关闭")
    await _refresh_chat_menu(callback, session, chat_id, repo)


@admin_router.callback_query(F.data.startswith("adm:pmode:"), SuperAdminFilter())
async def cb_proactive_mode(
    callback: CallbackQuery,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
    redis_client: aioredis.Redis | None = None,
) -> None:
    parts = callback.data.split(":", 3)
    chat_id = _parse_cb_chat_id(callback.data)
    mode = parts[3] if len(parts) > 3 else None
    if chat_id is None or mode not in PROACTIVE_MODES:
        await callback.answer("参数解析失败", show_alert=True)
        return

    repo = chat_repo or default_chat_repo
    chat = await _get_chat_or_alert(callback, session, chat_id, repo)
    if not chat:
        return
    r = redis_client or get_redis_client()
    await set_chat_proactive_config(
        r, session, chat_id=chat_id, chat_repo=repo, proactive_mode=mode
    )
    await session.commit()

    await callback.answer(f"介入模式已设为：{PROACTIVE_MODES[mode]}")
    await _refresh_chat_menu(callback, session, chat_id, repo)


@admin_router.callback_query(F.data.startswith("adm:cfgmenu:"), SuperAdminFilter())
async def cb_advanced_config_menu(
    callback: CallbackQuery,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
) -> None:
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer("参数解析失败", show_alert=True)
        return
    repo = chat_repo or default_chat_repo
    chat = await _get_chat_or_alert(callback, session, chat_id, repo)
    if not chat:
        return
    await _edit_panel(
        callback,
        "🔧 **主动讨论高级配置**\n\n点击配置项后直接发送新值，发送 /cancel 可取消：",
        _build_cfgmenu_keyboard(chat, chat_id),
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:cfg:"), SuperAdminFilter())
async def cb_advanced_config_input(
    callback: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
) -> None:
    """进入某高级配置项的文本输入状态"""
    parts = callback.data.split(":", 3)
    chat_id = _parse_cb_chat_id(callback.data)
    key = parts[3] if len(parts) > 3 else None
    if chat_id is None or key not in ADVANCED_CONFIG_ITEMS:
        await callback.answer("参数解析失败", show_alert=True)
        return
    repo = chat_repo or default_chat_repo
    chat = await _get_chat_or_alert(callback, session, chat_id, repo)
    if not chat:
        return

    db_field, label, hint = ADVANCED_CONFIG_ITEMS[key]
    current = getattr(chat, db_field, None)

    await state.clear()
    await state.set_state(AdminPanelInputState.waiting_config_value)
    await state.update_data(panel_chat_id=chat_id, config_key=key)
    await _edit_panel(
        callback,
        f"🔧 **{label}**\n\n当前值：`{current if current is not None else '未设置'}`\n\n"
        f"{hint}\n发送 /cancel 可取消。",
        InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="🔙 返回", callback_data=f"adm:cfgmenu:{chat_id}")]
            ]
        ),
    )
    await callback.answer()


def _parse_config_value(key: str, raw: str):
    """解析高级配置输入值；返回 (ok, 值或错误信息)。"""
    raw = raw.strip()
    if key == "quiet_hours":
        if raw in ("无", "none", "None", "NONE", ""):
            return True, None
        if QUIET_HOURS_RE.match(raw):
            return True, raw
        return False, "格式错误，应为 `HH:MM-HH:MM`（如 01:00-08:00）或发送 “无” 清除"
    try:
        val = int(raw)
    except ValueError:
        return False, "请输入整数"
    if val < 0:
        return False, "请输入非负整数"
    return True, val


@admin_router.message(
    AdminPanelInputState.waiting_config_value,
    SuperAdminFilter(),
    F.chat.type == "private",
    F.text,
)
async def handle_config_value_input(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
    redis_client: aioredis.Redis | None = None,
) -> None:
    bot = message.bot
    data = await state.get_data()
    chat_id = data.get("panel_chat_id")
    key = data.get("config_key")

    if not chat_id or key not in ADVANCED_CONFIG_ITEMS:
        await state.clear()
        await safe_send_message(bot, message.chat.id, "⚠️ 输入状态已失效，请重新操作。")
        return

    ok, parsed = _parse_config_value(key, message.text or "")
    if not ok:
        await safe_send_message(
            bot,
            message.chat.id,
            f"❌ {parsed}\n请重新发送，或发送 /cancel 取消。",
            reply_to_message_id=message.message_id,
        )
        return  # 保持在输入状态，允许重试

    db_field, label, _hint = ADVANCED_CONFIG_ITEMS[key]
    repo = chat_repo or default_chat_repo
    r = redis_client or get_redis_client()

    if key == "quiet_hours" and parsed is None:
        # 清除免打扰时段
        await repo.update_proactive_config(session, chat_id=chat_id, proactive_quiet_hours=None)
    else:
        await set_chat_proactive_config(
            r, session, chat_id=chat_id, chat_repo=repo, **{db_field: parsed}
        )
    await session.commit()
    await state.clear()

    display = parsed if parsed is not None else "已清除"
    await safe_send_message(bot, message.chat.id, f"✅ **{label}** 已更新为 `{display}`。")
    chat = await repo.get_chat(session, chat_id)
    if chat:
        await bot.send_message(
            chat_id=message.chat.id,
            text=markdown_to_telegram_html("🔧 **主动讨论高级配置**"),
            parse_mode="HTML",
            reply_markup=_build_cfgmenu_keyboard(chat, chat_id),
        )


@admin_router.callback_query(F.data.startswith("adm:reset_neg:"), SuperAdminFilter())
async def cb_reset_negative_feedback(
    callback: CallbackQuery,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
    redis_client: aioredis.Redis | None = None,
) -> None:
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer("参数解析失败", show_alert=True)
        return
    repo = chat_repo or default_chat_repo
    chat = await _get_chat_or_alert(callback, session, chat_id, repo)
    if not chat:
        return

    r = redis_client or get_redis_client()
    state_mgr = ProactiveStateManager(r)
    await state_mgr.clear_penalty_and_negative_feedbacks(chat_id)
    await repo.reset_negative_feedback(session, chat_id)
    await session.commit()

    await callback.answer("负反馈计数与惩罚静默已重置")
    chat = await repo.get_chat(session, chat_id)
    if chat:
        await _edit_panel(
            callback,
            "🔧 **主动讨论高级配置**",
            _build_cfgmenu_keyboard(chat, chat_id),
        )


# ---------------------------------------------------------------------------
# 统计查看（面板内展示）
# ---------------------------------------------------------------------------


def _back_to_menu_keyboard(chat_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔙 返回设置", callback_data=f"adm:menu:{chat_id}")]
        ]
    )


@admin_router.callback_query(F.data.startswith("adm:stats:"), SuperAdminFilter())
async def cb_chat_stats(
    callback: CallbackQuery,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
) -> None:
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer("参数解析失败", show_alert=True)
        return
    repo = chat_repo or default_chat_repo
    stats = await repo.get_chat_stats(session, chat_id)
    chat_rec = stats.get("chat")
    msg_count = stats.get("message_count", 0)
    chunk_count = stats.get("chunk_count", 0)

    if not chat_rec:
        await callback.answer(f"未找到群组 {chat_id} 的记录", show_alert=True)
        return

    text = (
        f"📊 **群组记忆统计 (`{chat_id}`)**\n\n"
        f"- **群组标题**：{chat_rec.title or '未知群组'}\n"
        f"- **运行状态**：{'🟢 已启用' if chat_rec.is_active else '🔴 未启用'}\n"
        f"- **当前时区**：`{chat_rec.timezone}`\n"
        f"- **导入来源**：`{chat_rec.ingestion_source}`\n"
        f"- **自定义人设**：{'已启用' if chat_rec.system_prompt else '未设置 (使用默认)'}\n"
        f"- **已记忆消息总数**：`{msg_count}` 条\n"
        f"- **长期分块记忆数**：`{chunk_count}` 块"
    )
    await _edit_panel(callback, text, _back_to_menu_keyboard(chat_id))
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:pstats:"), SuperAdminFilter())
async def cb_proactive_stats(
    callback: CallbackQuery,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
    redis_client: aioredis.Redis | None = None,
) -> None:
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer("参数解析失败", show_alert=True)
        return
    repo = chat_repo or default_chat_repo
    chat = await _get_chat_or_alert(callback, session, chat_id, repo)
    if not chat:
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

    text = (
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
    await _edit_panel(callback, text, _back_to_menu_keyboard(chat_id))
    await callback.answer()


# ---------------------------------------------------------------------------
# 代理对话（保留原有 FSM 流程，入口已并入控制台面板）
# ---------------------------------------------------------------------------


def _build_proxy_chat_keyboard(chats: list) -> InlineKeyboardMarkup:
    """构建用于选择代理群组的内联键盘"""
    buttons = []
    for c in chats:
        status_icon = "🟢" if c.is_active else "🔴"
        btn_text = f"{status_icon} {c.title or f'Chat {c.chat_id}'}"
        buttons.append(
            [InlineKeyboardButton(text=btn_text, callback_data=f"proxy_chat:{c.chat_id}")]
        )
    buttons.append([InlineKeyboardButton(text="❌ 取消", callback_data="proxy_cancel")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


@admin_router.message(Command("chat"), SuperAdminFilter(), F.chat.type == "private")
async def cmd_proxy_chat(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
) -> None:
    """在私聊中发起指定群组的代理问答会话（基于 FSM 有限状态机）"""
    bot = message.bot
    repo = chat_repo or default_chat_repo

    # /chat 不再接受 chat_id 参数，统一走内联键盘选择
    chats = await repo.list_all_chats(session)
    if not chats:
        await safe_send_message(
            bot,
            message.chat.id,
            "⚠️ 当前数据库中尚无任何群组记录。请先将 Bot 添加到目标群组中。",
            reply_to_message_id=message.message_id,
        )
        return

    await state.clear()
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

    await state.clear()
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
        f"👉 发送 /exit、/cancel 或点击下方按钮随时退出。"
    )
    if callback.message:
        await callback.message.edit_text(
            markdown_to_telegram_html(confirm_text), parse_mode="HTML", reply_markup=kb
        )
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
        await callback.message.edit_text(
            f"🔴 已退出【{title}】的代理会话模式，恢复管理员普通控制台。"
        )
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
            "ℹ️ 您当前未处于任何群组的代理会话模式中。\n发送 /chat 可选择目标群组进入会话。",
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
            "⚠️ 会话状态已失效，已退出代理模式。请重新发送 /chat 选择群组。",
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
