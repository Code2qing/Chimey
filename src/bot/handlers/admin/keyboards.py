"""管理员面板键盘与文本渲染。"""

import redis.asyncio as aioredis
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy.ext.asyncio import AsyncSession

from src.bot.utils.throttler import (
    DEFAULT_DAILY_LIMIT,
    DEFAULT_MAX_CONCURRENCY,
    get_flow_control_stats,
)
from src.db.redis import get_redis_client
from src.db.repositories import ChatRepository

from .consts import (
    ADVANCED_CONFIG_ITEMS,
    AGENT_FLOW_CONTROL_ITEMS,
    PROACTIVE_MODES,
    TZ_PRESETS,
)
from .utils import _edit_panel, _get_chat_or_alert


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


def _render_chat_menu_text(chat, mem_stats: dict | None = None, flow_stats: dict | None = None) -> str:
    active_tag = "🟢 已启用" if chat.is_active else "🔴 未启用"
    prompt_tag = "已自定义" if chat.system_prompt else "默认"
    proactive_tag = (
        f"🟢 开启（{PROACTIVE_MODES.get(chat.proactive_mode, chat.proactive_mode)}）"
        if chat.proactive_enabled
        else "🔴 关闭"
    )
    lines = [
        "⚙️ **群组设置**\n",
        f"**{chat.title or '未知群组'}** (`{chat.chat_id}`)\n",
        f"- 运行状态：{active_tag}",
        f"- 时区：`{chat.timezone}`",
        f"- 导入源：`{chat.ingestion_source}`",
        f"- 人设：{prompt_tag}",
        f"- 主动讨论：{proactive_tag}",
    ]
    if mem_stats is not None:
        lines.append(
            f"- 记忆消息：`{mem_stats.get('message_count', 0)}` 条 / "
            f"长期分块：`{mem_stats.get('chunk_count', 0)}` 块"
        )
    if flow_stats is not None:
        max_c = chat.agent_max_concurrency or DEFAULT_MAX_CONCURRENCY
        daily = chat.agent_daily_limit
        if daily is None:
            daily = DEFAULT_DAILY_LIMIT
        if daily == 0:
            flow_line = f"并发 `{flow_stats['sem_in_use']}/{max_c}` / 24h 问答：已禁用"
        else:
            flow_line = (
                f"并发 `{flow_stats['sem_in_use']}/{max_c}` / "
                f"24h 已用 `{flow_stats['daily_used']}/{daily}`"
            )
        lines.append(f"- 问答流控：{flow_line}")
    return "\n".join(lines)


async def _get_chat_menu_parts(
    session: AsyncSession,
    chat_id: int,
    repo: ChatRepository,
    redis_client: aioredis.Redis | None = None,
    chat=None,
) -> tuple:
    """组装群组设置面板所需数据：返回 (chat, 面板文本)。

    附带记忆统计与问答流控实时统计；Redis 不可用时流控统计降级为不展示。
    传入已查好的 chat 可避免重复查询。
    """
    chat = chat or await repo.get_chat(session, chat_id)
    if not chat:
        return None, None
    mem_stats = await repo.get_chat_message_counts(session, chat_id)
    try:
        r = redis_client or get_redis_client()
        flow_stats = await get_flow_control_stats(r, chat_id)
    except Exception:
        flow_stats = None
    return chat, _render_chat_menu_text(chat, mem_stats=mem_stats, flow_stats=flow_stats)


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
            [InlineKeyboardButton(text="🚦 问答流控", callback_data=f"adm:flowmenu:{cid}")],
            [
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


def _build_flowctl_keyboard(chat, chat_id: int) -> InlineKeyboardMarkup:
    """构建 Agent 问答流控配置菜单"""
    buttons = []
    for key, (db_field, label, _hint) in AGENT_FLOW_CONTROL_ITEMS.items():
        current = getattr(chat, db_field, None)
        buttons.append(
            [
                InlineKeyboardButton(
                    text=f"{label}：{current if current is not None else '未设置'}",
                    callback_data=f"adm:flow:{chat_id}:{key}",
                )
            ]
        )
    buttons.append([InlineKeyboardButton(text="🔙 返回设置", callback_data=f"adm:menu:{chat_id}")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def _render_flowctl_text(chat) -> str:
    return (
        "🚦 **问答流控配置**\n\n"
        f"并发问答数：`{chat.agent_max_concurrency}`（该群同时进行的问答上限）\n"
        f"24h 问答上限：`{chat.agent_daily_limit}`（滚动 24 小时内问答次数上限）\n\n"
        "点击下方按钮修改，并发数至少为 1。"
    )


async def _refresh_chat_menu(
    callback: CallbackQuery,
    session: AsyncSession,
    chat_id: int,
    repo: ChatRepository,
    redis_client: aioredis.Redis | None = None,
) -> None:
    """操作完成后原地刷新群组设置面板（含记忆统计与流控实时统计）"""
    chat = await _get_chat_or_alert(callback, session, chat_id, repo)
    if not chat:
        return
    _, text = await _get_chat_menu_parts(session, chat_id, repo, redis_client, chat=chat)
    await _edit_panel(callback, text, _build_chat_menu_keyboard(chat))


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
