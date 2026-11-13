"""管理员面板键盘与文本渲染。"""

import redis.asyncio as aioredis
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

from src.bot.utils.throttler import (
    DEFAULT_DAILY_LIMIT,
    DEFAULT_MAX_CONCURRENCY,
    get_flow_control_stats,
)
from src.db.models import ChatLLMConfig
from src.db.redis import get_redis_client
from src.db.repositories import ChatRepository
from src.db.session import SessionFactory
from src.services.billing import format_credit_amount, format_limit_amount

from .consts import (
    ADVANCED_CONFIG_ITEMS,
    AGENT_FLOW_CONTROL_ITEMS,
    PROACTIVE_MODES,
    TZ_PRESETS,
)
from .utils import _edit_panel


def _build_root_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📋 群组管理", callback_data="adm:groups")],
            [InlineKeyboardButton(text="🤖 机器人管理", callback_data="adm:bots")],
            [InlineKeyboardButton(text="🌐 模型与供应商", callback_data="adm:llmhub")],
            [InlineKeyboardButton(text="💬 代理对话", callback_data="adm:proxy")],
        ]
    )


def _render_root_text() -> str:
    return (
        "👑 **超级管理员控制台 (Memoflow)**\n\n"
        "欢迎回来，所有群组、机器人与大模型配置均可通过下方按钮完成，无需手打命令。\n\n"
        "📋 **群组管理**：查看群组列表并进入设置面板\n"
        "🤖 **机器人管理**：纳管多个 Bot 实例、查看状态与在线添加\n"
        "🌐 **模型与供应商**：管理多供应商、模型能力/单价与全局默认绑定\n"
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


def _render_chat_menu_text(
    chat,
    mem_stats: dict | None = None,
    flow_stats: dict | None = None,
    llm_model: str | None = None,
) -> str:
    active_tag = "🟢 已启用" if chat.is_active else "🔴 未启用"
    prompt_tag = "已自定义" if chat.system_prompt else "默认"
    proactive_tag = (
        f"🟢 开启（{PROACTIVE_MODES.get(chat.proactive_mode, chat.proactive_mode)}）"
        if chat.proactive_enabled
        else "🔴 关闭"
    )
    llm_tag = f"按群 `{llm_model}`" if llm_model else "全局默认"
    lines = [
        "⚙️ **群组设置**\n",
        f"**{chat.title or '未知群组'}** (`{chat.chat_id}`)\n",
        f"- 运行状态：{active_tag}",
        f"- 时区：`{chat.timezone}`",
        f"- 导入源：`{chat.ingestion_source}`",
        f"- 负责 Bot：`{getattr(chat, 'bot_id', None) or '未指定(首个自动绑定)'}`",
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
        if not isinstance(daily, (int, float)):
            daily = DEFAULT_DAILY_LIMIT
        if daily <= 0:
            flow_line = f"并发 `{flow_stats['sem_in_use']}/{max_c}` / 今日问答：已禁用"
        else:
            raw_used = float(flow_stats.get("daily_used", 0.0) or 0.0)
            used_str = (
                format_limit_amount(raw_used)
                if raw_used.is_integer()
                else format_credit_amount(raw_used)
            )
            limit_str = format_limit_amount(float(daily))
            q_limit = getattr(chat, "agent_daily_question_limit", 200)
            if not isinstance(q_limit, int) or isinstance(q_limit, bool):
                q_limit = 200
            q_count = flow_stats.get("daily_question_count", 0)
            q_str = f"{q_count}/{q_limit}"
            flow_line = (
                f"并发 `{flow_stats['sem_in_use']}/{max_c}` / "
                f"今日 Credits `{used_str}/{limit_str}` / "
                f"今日次数 `{q_str}`"
            )
        lines.append(f"- 问答流控：{flow_line}")
    lines.append(f"- LLM：{llm_tag}")
    return "\n".join(lines)


async def _get_chat_menu_parts(
    session_factory: SessionFactory,
    chat_id: int,
    repo: ChatRepository,
    redis_client: aioredis.Redis | None = None,
    chat=None,
) -> tuple:
    """组装群组设置面板所需数据：短只读事务查 DB 并释放后读 Redis 实时流控，返回 (chat, 面板文本)。"""
    async with session_factory() as session:
        chat = chat or await repo.get_chat(session, chat_id)
        if not chat:
            return None, None
        mem_stats = await repo.get_chat_message_counts(session, chat_id)
        llm_cfg = await repo.get_llm_config(session, chat_id)
        llm_model = (
            llm_cfg.main_model.display_name
            if isinstance(llm_cfg, ChatLLMConfig) and llm_cfg.main_model
            else None
        )
    try:
        r = redis_client or get_redis_client()
        try:
            flow_stats = await get_flow_control_stats(
                r, chat_id, session_factory=session_factory, timezone_str=chat.timezone
            )
        except TypeError:
            flow_stats = await get_flow_control_stats(r, chat_id)
    except Exception:
        flow_stats = None
    return chat, _render_chat_menu_text(
        chat, mem_stats=mem_stats, flow_stats=flow_stats, llm_model=llm_model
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
            [InlineKeyboardButton(text="🚦 问答流控", callback_data=f"adm:flowmenu:{cid}")],
            [InlineKeyboardButton(text="🤖 LLM 配置", callback_data=f"adm:llmmenu:{cid}")],
            [InlineKeyboardButton(text="🤖 切换负责 Bot", callback_data=f"adm:cbot_menu:{cid}")],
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
        if key == "daily_limit" and current is not None:
            disp = format_limit_amount(float(current))
        else:
            disp = current if current is not None else "未设置"
        buttons.append(
            [
                InlineKeyboardButton(
                    text=f"{label}：{disp}",
                    callback_data=f"adm:flow:{chat_id}:{key}",
                )
            ]
        )
    buttons.append([InlineKeyboardButton(text="🔙 返回设置", callback_data=f"adm:menu:{chat_id}")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def _render_flowctl_text(chat) -> str:
    count = getattr(chat, "agent_user_rate_limit_count", 5)
    window = getattr(chat, "agent_user_rate_limit_window", 600)
    daily_disp = format_limit_amount(float(getattr(chat, "agent_daily_limit", 1000.0) or 0.0))
    q_limit = getattr(chat, "agent_daily_question_limit", 200)
    if not isinstance(q_limit, int) or isinstance(q_limit, bool):
        q_limit = 200
    return (
        "🚦 **问答流控配置**\n\n"
        f"并发问答数：`{chat.agent_max_concurrency}`（该群同时进行的问答上限）\n"
        f"每日 Credits 限额：`{daily_disp}`（按群时区每日 00:00 重置；准入预检拦截超额请求，临界点允许当前在途并发问答完成结算）\n"
        f"每日问答次数上限：`{q_limit}`（按群时区每日 00:00 重置；Credits 限额之外的次数保底，放行时计数、超限原子拦截）\n"
        f"个人频次上限：`{count}`（单人时间窗口内最多提问次数）\n"
        f"个人时间窗口：`{window}` 秒（单人流控滑动时间窗口）\n\n"
        "点击下方按钮修改，并发数/频次上限/时间窗口至少为 1。"
    )


async def _refresh_chat_menu(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    chat_id: int,
    repo: ChatRepository,
    redis_client: aioredis.Redis | None = None,
) -> None:
    """操作完成后原地刷新群组设置面板（含记忆统计与流控实时统计）"""
    chat, text = await _get_chat_menu_parts(session_factory, chat_id, repo, redis_client)
    if not chat:
        await callback.answer(f"未找到群组 {chat_id} 的记录", show_alert=True)
        return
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
    buttons.append([InlineKeyboardButton(text="🔙 返回控制台", callback_data="adm:root")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def _build_bots_keyboard(bots: list) -> InlineKeyboardMarkup:
    """构建机器人资产列表键盘"""
    buttons = []
    for b in bots:
        icon = "🟢" if b.is_active else "🔴"
        default_tag = " [主控]" if b.is_default else ""
        btn_text = f"{icon} @{b.username}{default_tag} ({b.display_name})"
        buttons.append(
            [InlineKeyboardButton(text=btn_text, callback_data=f"adm:bot:view:{b.bot_id}")]
        )
    buttons.append(
        [
            InlineKeyboardButton(text="➕ 添加新机器人", callback_data="adm:bot:add"),
            InlineKeyboardButton(text="🔙 返回控制台", callback_data="adm:root"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def _build_bot_detail_keyboard(
    bot_id: int, is_active: bool, is_default: bool
) -> InlineKeyboardMarkup:
    """构建机器人详情操作键盘"""
    rows = []
    if not is_default:
        toggle_text = "🔴 停用机器人" if is_active else "🟢 启用机器人"
        rows.append(
            [InlineKeyboardButton(text=toggle_text, callback_data=f"adm:bot:toggle:{bot_id}")]
        )
    else:
        rows.append(
            [
                InlineKeyboardButton(
                    text="🔒 主控默认机器人（受保护）", callback_data=f"adm:bot:view:{bot_id}"
                )
            ]
        )
    if not is_default and is_active:
        rows.append(
            [
                InlineKeyboardButton(
                    text="⭐ 设为主控默认", callback_data=f"adm:bot:setdefault:{bot_id}"
                )
            ]
        )
    rows.append([InlineKeyboardButton(text="🔙 返回机器人列表", callback_data="adm:bots")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _build_assign_bot_keyboard(
    chat_id: int, bots: list, current_bot_id: int | None
) -> InlineKeyboardMarkup:
    """构建群组负责机器人切换键盘"""
    buttons = []
    for b in bots:
        is_current = b.bot_id == current_bot_id
        check_mark = "✅ " if is_current else ""
        btn_text = f"{check_mark}@{b.username} ({b.display_name})"
        buttons.append(
            [
                InlineKeyboardButton(
                    text=btn_text, callback_data=f"adm:cbot_set:{chat_id}:{b.bot_id}"
                )
            ]
        )
    buttons.append(
        [InlineKeyboardButton(text="🔙 返回群组设置", callback_data=f"adm:menu:{chat_id}")]
    )
    return InlineKeyboardMarkup(inline_keyboard=buttons)
