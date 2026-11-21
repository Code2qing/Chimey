"""管理员面板键盘与文本渲染。"""

import html

import redis.asyncio as aioredis
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

from src.bot.utils.throttler import (
    DEFAULT_DAILY_LIMIT,
    DEFAULT_MAX_CONCURRENCY,
    get_flow_control_stats,
)
from src.db.models import ChatLLMConfig
from src.db.redis import get_redis_client
from src.db.repositories import BotRepository, ChatRepository
from src.db.repositories import bot_repo as default_bot_repo
from src.db.repositories import chat_repo as default_chat_repo
from src.db.session import SessionFactory
from src.services.billing import format_credit_amount, format_limit_amount
from src.services.persona import (
    format_persona_summary_label,
    resolve_chat_persona,
    truncate_label,
)

from .consts import PROACTIVE_MODES
from .group_keyboards import (
    _build_basic_settings_keyboard,
    _build_flowctl_keyboard,
    _build_tzmenu_keyboard,
    _render_basic_settings_text,
    _render_flowctl_text,
)
from .utils import _build_pagination_row, _edit_panel, _paginate_items

__all__ = [
    "_build_assign_bot_keyboard",
    "_build_bot_detail_keyboard",
    "_build_bots_keyboard",
    "_build_chat_menu_keyboard",
    "_build_flowctl_keyboard",
    "_build_groups_keyboard",
    "_build_proxy_chat_keyboard",
    "_build_root_keyboard",
    "_build_tzmenu_keyboard",
    "_filter_chats",
    "_get_chat_menu_bundle",
    "_load_basic_settings_parts",
    "_load_root_overview",
    "_refresh_basic_settings",
    "_refresh_chat_menu",
    "_render_chat_menu_text",
    "_render_flowctl_text",
    "_render_groups_text",
    "_render_proxy_chats_text",
    "_render_root_text",
]

GROUPS_PAGE_SIZE = 6
_PROACTIVE_SHORT_LABELS = {"all": "全", "utility_only": "实用", "banter_only": "闲聊"}


def _build_root_keyboard() -> InlineKeyboardMarkup:
    """构建控制台首页键盘。"""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📋 群组管理", callback_data="adm:groups"),
                InlineKeyboardButton(text="💬 代理对话", callback_data="adm:proxy"),
            ],
            [
                InlineKeyboardButton(text="🤖 机器人管理", callback_data="adm:bots"),
                InlineKeyboardButton(text="🌐 模型与供应商", callback_data="adm:llmhub"),
            ],
            [
                InlineKeyboardButton(text="🎭 预设人设", callback_data="adm:personas:0"),
            ],
        ]
    )


def _render_root_text(
    total_chats: int | None = None,
    active_chats: int | None = None,
    active_bots: int | None = None,
) -> str:
    """渲染控制台首页文本（受控 HTML，支持可选全局概览计数）。"""
    overview = ""
    if total_chats is not None and active_chats is not None:
        bot_part = (
            f" ｜ 在线 Bot <code>{active_bots}</code> 个" if active_bots is not None else ""
        )
        overview = (
            f"📊 <b>系统概览</b>：已托管 <code>{total_chats}</code> 群"
            f"（启用 <code>{active_chats}</code>）{bot_part}\n\n"
        )
    return (
        "👑 <b>超级管理员控制台 (Memoflow)</b>\n\n"
        f"{overview}"
        "📋 <b>群组管理</b>：群组启停、人设、主动讨论、流控与 LLM\n"
        "💬 <b>代理对话</b>：在私聊中代入指定群组记忆问答\n"
        "🤖 <b>机器人管理</b>：多 Bot 实例状态与在线纳管\n"
        "🌐 <b>模型与供应商</b>：供应商密钥、模型单价与全局默认\n"
        "🎭 <b>预设人设</b>：维护全局人设模板，支持群组复用与群管切换\n\n"
        "💡 文本输入过程中可随时发送 /cancel 取消。"
    )


async def _load_root_overview(
    session_factory: SessionFactory | None,
    chat_repo: ChatRepository = default_chat_repo,
    bot_repo: BotRepository = default_bot_repo,
) -> tuple[int | None, int | None, int | None]:
    """短只读事务查询控制台首页全局计数；未传 session_factory 时跳过。"""
    if session_factory is None:
        return None, None, None
    try:
        async with session_factory() as session:
            chats = await chat_repo.list_all_chats(session)
            bots = await bot_repo.list_active_bots(session)
        return len(chats), sum(1 for c in chats if c.is_active), len(bots)
    except Exception:
        return None, None, None


def _filter_chats(chats: list, status_filter: str = "all") -> list:
    """按启用状态筛选群组列表。"""
    if status_filter == "active":
        return [c for c in chats if c.is_active]
    if status_filter == "inactive":
        return [c for c in chats if not c.is_active]
    return list(chats)


def _render_groups_text(chats: list, status_filter: str = "all") -> str:
    """渲染群组列表顶部概览文本（受控 HTML）。"""
    total = len(chats)
    active = sum(1 for c in chats if c.is_active)
    inactive = total - active
    filter_names = {"all": "全部", "active": "仅已启用", "inactive": "仅已停用"}
    cur_label = filter_names.get(status_filter, "全部")
    return (
        f"📋 <b>已托管群组列表</b>（共 <code>{total}</code> ｜ 🟢 <code>{active}</code> ｜ 🔴 <code>{inactive}</code>）\n\n"
        f"当前视图：<b>{html.escape(cur_label)}</b>，点击下方群组进入设置面板："
    )


def _build_groups_keyboard(
    chats: list, status_filter: str = "all", page: int = 0
) -> InlineKeyboardMarkup:
    """构建带状态筛选 Tab 与分页导航的群组列表键盘。"""
    total = len(chats)
    active_cnt = sum(1 for c in chats if c.is_active)
    inactive_cnt = total - active_cnt
    filter_specs = [
        ("all", f"全部 ({total})"),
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
        rows.append([InlineKeyboardButton(text="（该筛选下暂无群组）", callback_data="adm:noop")])

    nav_row = _build_pagination_row(cur_page, total_pages, f"adm:groups:{status_filter}")
    if nav_row:
        rows.append(nav_row)
    rows.append([InlineKeyboardButton(text="🔙 返回控制台", callback_data="adm:root")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _render_chat_menu_text(
    chat,
    mem_stats: dict | None = None,
    flow_stats: dict | None = None,
    llm_model: str | None = None,
) -> str:
    """渲染群组设置面板正文摘要（受控 HTML，动态字段严格转义）。"""
    active_tag = "🟢 已启用" if chat.is_active else "🔴 未启用"
    prompt_tag = html.escape(format_persona_summary_label(chat))
    proactive_mode_disp = html.escape(
        str(PROACTIVE_MODES.get(chat.proactive_mode, chat.proactive_mode))
    )
    proactive_tag = (
        f"🟢 开启（{proactive_mode_disp}）"
        if chat.proactive_enabled
        else "🔴 关闭"
    )
    llm_tag = f"按群 <code>{html.escape(llm_model)}</code>" if llm_model else "全局默认"
    raw_bot_id = getattr(chat, "bot_id", None)
    bot_id_disp = (
        raw_bot_id
        if isinstance(raw_bot_id, int) and not isinstance(raw_bot_id, bool)
        else "自动绑定"
    )
    safe_title = html.escape(chat.title or "未知群组")
    safe_tz = html.escape(str(chat.timezone))
    safe_source = html.escape(str(chat.ingestion_source))
    lines = [
        "⚙️ <b>群组设置</b>\n",
        f"<b>{safe_title}</b> (<code>{chat.chat_id}</code>)\n",
        f"- 运行状态：{active_tag} ｜ 负责 Bot：<code>{bot_id_disp}</code>",
        f"- 基础环境：时区 <code>{safe_tz}</code> ｜ 导入源 <code>{safe_source}</code>",
        f"- 人设：{prompt_tag} ｜ LLM：{llm_tag}",
        f"- 主动讨论：{proactive_tag}",
    ]
    if mem_stats is not None:
        lines.append(
            f"- 记忆消息：<code>{mem_stats.get('message_count', 0)}</code> 条 / "
            f"长期分块：<code>{mem_stats.get('chunk_count', 0)}</code> 块"
        )
    if flow_stats is not None:
        lines.append(f"- 问答流控：{_format_flow_summary(chat, flow_stats)}")
    return "\n".join(lines)


def _format_flow_summary(chat, flow_stats: dict) -> str:
    max_c = chat.agent_max_concurrency or DEFAULT_MAX_CONCURRENCY
    daily = chat.agent_daily_limit
    if not isinstance(daily, (int, float)):
        daily = DEFAULT_DAILY_LIMIT
    if daily <= 0:
        return f"并发 <code>{flow_stats['sem_in_use']}/{max_c}</code> / 今日问答：已禁用"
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
    return (
        f"并发 <code>{flow_stats['sem_in_use']}/{max_c}</code> / "
        f"今日 Credits <code>{used_str}/{limit_str}</code> / "
        f"今日次数 <code>{q_count}/{q_limit}</code>"
    )


async def _get_chat_menu_bundle(
    session_factory: SessionFactory,
    chat_id: int,
    repo: ChatRepository,
    redis_client: aioredis.Redis | None = None,
    chat=None,
) -> tuple:
    """组装群组设置面板所需数据，返回 (chat, 面板文本, 按群主模型名称)。"""
    async with session_factory() as session:
        chat = chat or await repo.get_chat(session, chat_id)
        if not chat:
            return None, None, None
        mem_stats = await repo.get_chat_message_counts(session, chat_id)
        llm_cfg = await repo.get_llm_config(session, chat_id)
        llm_model = (
            llm_cfg.main_model.display_name
            if isinstance(llm_cfg, ChatLLMConfig) and llm_cfg.main_model
            else None
        )
    try:
        r = redis_client or get_redis_client()
        flow_stats = await get_flow_control_stats(
            r, chat_id, session_factory=session_factory, timezone_str=chat.timezone
        )
    except Exception:
        flow_stats = None
    text = _render_chat_menu_text(
        chat, mem_stats=mem_stats, flow_stats=flow_stats, llm_model=llm_model
    )
    return chat, text, llm_model


def _build_chat_menu_keyboard(chat, llm_model: str | None = None) -> InlineKeyboardMarkup:
    """构建精简后的群组设置首页键盘（5 行、8 按钮，低频项下沉至二级子面板）。"""
    cid = chat.chat_id
    active_btn = "🟢 运行中（停用）" if chat.is_active else "🔴 已停用（启用）"
    persona_state = resolve_chat_persona(chat)
    if persona_state.mode == "custom":
        prompt_btn_text = "🎭 人设：已自定义"
    elif persona_state.mode == "preset" and persona_state.preset_name:
        prompt_btn_text = f"🎭 人设：{truncate_label(persona_state.preset_name, 10)}"
    else:
        prompt_btn_text = "🎭 人设：默认"
    prompt_btn = InlineKeyboardButton(text=prompt_btn_text, callback_data=f"adm:promptmenu:{cid}")
    llm_btn_text = "🧠 LLM：按群" if llm_model else "🧠 LLM：全局默认"
    if chat.proactive_enabled:
        short_mode = _PROACTIVE_SHORT_LABELS.get(chat.proactive_mode, "开")
        pro_btn_text = f"📣 主动：已开·{short_mode}"
    else:
        pro_btn_text = "📣 主动：已关"

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=active_btn, callback_data=f"adm:toggle_active:{cid}"),
                InlineKeyboardButton(text="💬 代理对话", callback_data=f"proxy_chat:{cid}"),
            ],
            [
                prompt_btn,
                InlineKeyboardButton(text=llm_btn_text, callback_data=f"adm:llmmenu:{cid}"),
            ],
            [
                InlineKeyboardButton(text=pro_btn_text, callback_data=f"adm:promenu:{cid}"),
                InlineKeyboardButton(text="🚦 问答流控", callback_data=f"adm:flowmenu:{cid}"),
            ],
            [
                InlineKeyboardButton(
                    text="⚙️ 基础设置（时区 · 导入源 · Bot）",
                    callback_data=f"adm:basic:{cid}",
                )
            ],
            [InlineKeyboardButton(text="🔙 返回群组列表", callback_data="adm:groups")],
        ]
    )


async def _refresh_chat_menu(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    chat_id: int,
    repo: ChatRepository,
    redis_client: aioredis.Redis | None = None,
) -> bool:
    """操作完成后原地刷新群组设置面板；群组不存在时已弹窗提示并返回 False。"""
    chat, text, llm_model = await _get_chat_menu_bundle(
        session_factory, chat_id, repo, redis_client
    )
    if not chat:
        await callback.answer(f"未找到群组 {chat_id} 的记录", show_alert=True)
        return False
    await _edit_panel(
        callback, text, _build_chat_menu_keyboard(chat, llm_model=llm_model), is_html=True
    )
    return True


async def _load_basic_settings_parts(
    session_factory: SessionFactory,
    chat_id: int,
    repo: ChatRepository,
    bot_repo: BotRepository = default_bot_repo,
) -> tuple:
    """读取群组及负责 Bot 显示名称，返回 (chat, 文本, 键盘)。"""
    async with session_factory() as session:
        chat = await repo.get_chat(session, chat_id)
        if not chat:
            return None, None, None
        bot_label = None
        assigned_id = getattr(chat, "bot_id", None)
        if isinstance(assigned_id, int) and not isinstance(assigned_id, bool):
            try:
                bot_acc = await bot_repo.get_bot(session, assigned_id)
                if bot_acc and getattr(bot_acc, "username", None):
                    bot_label = f"@{bot_acc.username}"
            except Exception:
                bot_label = None
    return (
        chat,
        _render_basic_settings_text(chat, bot_label=bot_label),
        _build_basic_settings_keyboard(chat, bot_label=bot_label),
    )


async def _refresh_basic_settings(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    chat_id: int,
    repo: ChatRepository,
    bot_repo: BotRepository = default_bot_repo,
) -> bool:
    """原地刷新「⚙️ 基础设置」二级子面板；群组不存在时已弹窗提示并返回 False。"""
    chat, text, kb = await _load_basic_settings_parts(session_factory, chat_id, repo, bot_repo)
    if not chat:
        await callback.answer(f"未找到群组 {chat_id} 的记录", show_alert=True)
        return False
    await _edit_panel(callback, text, kb, is_html=True)
    return True


def _render_proxy_chats_text(chats: list) -> str:
    return (
        f"💬 <b>请选择要进入对话上下文的目标群组</b>（共 <code>{len(chats)}</code> 个）："
    )


def _build_proxy_chat_keyboard(chats: list, page: int = 0) -> InlineKeyboardMarkup:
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
    nav_row = _build_pagination_row(cur_page, total_pages, "adm:proxy:p")
    if nav_row:
        rows.append(nav_row)
    rows.append([InlineKeyboardButton(text="🔙 返回控制台", callback_data="adm:root")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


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
        [InlineKeyboardButton(text="🔙 返回基础设置", callback_data=f"adm:basic:{chat_id}")]
    )
    return InlineKeyboardMarkup(inline_keyboard=buttons)
