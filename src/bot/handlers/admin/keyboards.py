"""管理员面板键盘与文本渲染。"""

import html

import redis.asyncio as aioredis
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

from src.bot.manager import bot_manager
from src.bot.utils.throttler import (
    DEFAULT_DAILY_LIMIT,
    DEFAULT_MAX_CONCURRENCY,
    get_flow_control_stats,
)
from src.db.models import ChatLLMConfig, ChatTTSConfig
from src.db.redis import get_redis_client
from src.db.repositories import ChatRepository
from src.db.repositories import chat_repo as default_chat_repo
from src.db.repositories.llm import LLMRepository
from src.db.repositories.llm import llm_repo as default_llm_repo
from src.db.repositories.tts import tts_repo as default_tts_repo
from src.db.session import SessionFactory
from src.services.billing import GLOBAL_CONFIG_CHAT_ID, format_credit_amount, format_limit_amount
from src.services.persona import (
    format_persona_summary_label,
    resolve_chat_persona,
    truncate_label,
)

from .bot_keyboards import (
    _build_assign_bot_keyboard,
    _build_bot_detail_keyboard,
    _build_bots_keyboard,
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
    """构建控制台首页键盘（日常运营入口 + 统一全局配置中心）。"""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📋 群组管理", callback_data="adm:groups"),
                InlineKeyboardButton(text="💬 代理对话", callback_data="adm:proxy"),
            ],
            [
                InlineKeyboardButton(text="🤖 机器人管理", callback_data="adm:bots"),
                InlineKeyboardButton(text="🎭 预设人设", callback_data="adm:personas:0"),
            ],
            [
                InlineKeyboardButton(text="⚙️ 全局配置", callback_data="adm:gcfg"),
                InlineKeyboardButton(text="🔐 MCP 授权", callback_data="adm:mo:p:0"),
            ],
        ]
    )


def _render_root_text(
    total_chats: int | None = None,
    active_chats: int | None = None,
    active_bots: int | None = None,
    has_main_model: bool | None = None,
) -> str:
    """渲染控制台首页文本（受控 HTML，支持可选全局概览计数与冷启动引导）。"""
    overview = ""
    if total_chats is not None and active_chats is not None:
        bot_part = (
            f" ｜ 在线 Bot <code>{active_bots}</code> 个" if active_bots is not None else ""
        )
        overview = (
            f"📊 <b>系统概览</b>：已托管 <code>{total_chats}</code> 群"
            f"（启用 <code>{active_chats}</code>）{bot_part}\n\n"
        )
    setup_hints: list[str] = []
    if has_main_model is False:
        setup_hints.append(
            "⚠️ <b>尚未配置默认主模型</b>：请先进入「⚙️ 全局配置 → 🌐 模型与供应商」完成接入，群内才可对话。"
        )
    if total_chats and active_chats == 0:
        setup_hints.append(
            "💡 当前暂无已启用群组：请进入「📋 群组管理」开启，或直接发送 <code>/activate &lt;群ID&gt;</code>。"
        )
    hint_block = ("\n".join(setup_hints) + "\n\n") if setup_hints else ""
    return (
        "👑 <b>超级管理员控制台 (Chimey)</b>\n\n"
        f"{overview}"
        f"{hint_block}"
        "📋 <b>群组管理</b>：群组启停、人设、主动讨论、流控与 LLM\n"
        "💬 <b>代理对话</b>：在私聊中代入指定群组记忆问答\n"
        "🤖 <b>机器人管理</b>：查看已加载的在线 Bot 与管辖群组\n"
        "🎭 <b>预设人设</b>：维护全局人设模板，支持群组复用与群管切换\n"
        "⚙️ <b>全局配置</b>：统一管理模型与供应商、向量检索、语音 TTS、网络搜索、主动引擎与运维参数\n"
        "🔐 <b>MCP 授权</b>：查看已授权的外部 MCP 客户端会话，支持单个注销或一键全部下线\n\n"
        "💡 文本输入过程中可随时发送 /cancel 取消。"
    )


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
    tts_enabled: bool | None = None,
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
    assigned_bot_id = (
        raw_bot_id
        if isinstance(raw_bot_id, int) and not isinstance(raw_bot_id, bool)
        else None
    )
    bot_id_disp = html.escape(bot_manager.format_bot_label(assigned_bot_id))
    safe_title = html.escape(chat.title or "未知群组")
    safe_tz = html.escape(str(chat.timezone))
    safe_source = html.escape(str(chat.ingestion_source))
    lines = [
        "⚙️ <b>群组设置</b>\n",
        f"<b>{safe_title}</b> (<code>{chat.chat_id}</code>)\n",
        f"- 运行状态：{active_tag} ｜ 负责 Bot：<code>{bot_id_disp}</code>",
        f"- 基础环境：时区 <code>{safe_tz}</code> ｜ 导入源 <code>{safe_source}</code>",
        f"- 人设：{prompt_tag} ｜ LLM：{llm_tag}",
        f"- 主动讨论：{proactive_tag} ｜ 语音回复：{'🟢 开启' if tts_enabled else '🔴 关闭'}",
    ]
    if mem_stats is not None:
        msg_raw = mem_stats.get("message_count", 0)
        chunk_raw = mem_stats.get("chunk_count", 0)
        msg_disp = f"~{msg_raw:,}" if mem_stats.get("message_count_estimated") else f"{msg_raw:,}"
        chunk_disp = f"~{chunk_raw:,}" if mem_stats.get("chunk_count_estimated") else f"{chunk_raw:,}"
        lines.append(
            f"- 记忆消息：<code>{msg_disp}</code> 条 / 长期分块：<code>{chunk_disp}</code> 块"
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
            return None, None, None, False
        mem_stats = await repo.get_chat_message_counts(session, chat_id, prefer_estimate=True)
        llm_cfg = await repo.get_llm_config(session, chat_id)
        llm_model = (
            llm_cfg.main_model.display_name
            if isinstance(llm_cfg, ChatLLMConfig) and llm_cfg.main_model
            else None
        )
        raw_tts_cfg = await default_tts_repo.get_chat_config(session, chat_id)
        tts_enabled = bool(isinstance(raw_tts_cfg, ChatTTSConfig) and raw_tts_cfg.enabled)
    try:
        r = redis_client or get_redis_client()
        flow_stats = await get_flow_control_stats(
            r, chat_id, session_factory=session_factory, timezone_str=chat.timezone
        )
    except Exception:
        flow_stats = None
    text = _render_chat_menu_text(
        chat, mem_stats=mem_stats, flow_stats=flow_stats, llm_model=llm_model, tts_enabled=tts_enabled
    )
    return chat, text, llm_model, tts_enabled


def _build_chat_menu_keyboard(
    chat, llm_model: str | None = None, tts_enabled: bool = False
) -> InlineKeyboardMarkup:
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
                    text="🔊 语音：已开" if tts_enabled else "🔊 语音：已关",
                    callback_data=f"adm:ttsmenu:{cid}",
                ),
                InlineKeyboardButton(text="⚙️ 基础设置", callback_data=f"adm:basic:{cid}"),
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
    chat, text, llm_model, tts_enabled = await _get_chat_menu_bundle(
        session_factory, chat_id, repo, redis_client
    )
    if not chat:
        await callback.answer(f"未找到群组 {chat_id} 的记录", show_alert=True)
        return False
    await _edit_panel(
        callback,
        text,
        _build_chat_menu_keyboard(chat, llm_model=llm_model, tts_enabled=tts_enabled),
        is_html=True,
    )
    return True


async def _load_basic_settings_parts(
    session_factory: SessionFactory,
    chat_id: int,
    repo: ChatRepository,
) -> tuple:
    """读取群组及负责 Bot 显示名称，返回 (chat, 文本, 键盘)。"""
    async with session_factory() as session:
        chat = await repo.get_chat(session, chat_id)
        if not chat:
            return None, None, None
    assigned_id = getattr(chat, "bot_id", None)
    bot_label = (
        bot_manager.format_bot_label(assigned_id)
        if isinstance(assigned_id, int) and not isinstance(assigned_id, bool)
        else None
    )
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
) -> bool:
    """原地刷新「⚙️ 基础设置」二级子面板；群组不存在时已弹窗提示并返回 False。"""
    chat, text, kb = await _load_basic_settings_parts(session_factory, chat_id, repo)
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
