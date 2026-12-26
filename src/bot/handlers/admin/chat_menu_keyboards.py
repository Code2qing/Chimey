"""管理员面板：单群设置首页与基础设置子面板的文本渲染、键盘构建与刷新辅助。"""

import html

import redis.asyncio as aioredis
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

from src.bot.manager import bot_manager
from src.bot.utils.throttler import (
    DEFAULT_DAILY_LIMIT,
    DEFAULT_MAX_CONCURRENCY,
)
from src.db.models import ChatLLMConfig, ChatReportConfig, ChatTTSConfig
from src.db.redis import get_redis_client
from src.db.repositories import ChatRepository
from src.db.repositories.report import report_repo as default_report_repo
from src.db.repositories.tts import tts_repo as default_tts_repo
from src.db.session import SessionFactory
from src.i18n import resolve_admin_locale, t
from src.services.billing import format_credit_amount, format_limit_amount
from src.services.persona import (
    format_persona_summary_label,
    resolve_chat_persona,
    truncate_label,
)

from .consts import get_proactive_mode_label
from .group_keyboards import (
    _build_basic_settings_keyboard,
    _format_chat_lang_display,
    _render_basic_settings_text,
)
from .report_keyboards import format_report_summary_short
from .user_memory_keyboards import get_memory_mode_label
from .utils import _edit_panel


def _format_flow_summary(chat, flow_stats: dict, locale: str | None = None) -> str:
    """格式化单群并发、积分与今日问答次数摘要。"""
    max_c = chat.agent_max_concurrency or DEFAULT_MAX_CONCURRENCY
    daily = chat.agent_daily_limit
    if not isinstance(daily, (int, float)):
        daily = DEFAULT_DAILY_LIMIT
    if daily <= 0:
        return t("adm.chat.flow_disabled", locale, in_use=flow_stats["sem_in_use"], max_c=max_c)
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
    return t(
        "adm.chat.flow_summary",
        locale,
        in_use=flow_stats["sem_in_use"],
        max_c=max_c,
        used=used_str,
        limit=limit_str,
        q_count=q_count,
        q_limit=q_limit,
    )


def _render_chat_menu_text(
    chat,
    mem_stats: dict | None = None,
    flow_stats: dict | None = None,
    llm_model: str | None = None,
    tts_enabled: bool | None = None,
    *,
    locale: str | None = None,
) -> str:
    """渲染群组设置面板正文摘要（受控 HTML，动态字段严格转义）。"""
    active_tag = t("adm.chat.status_on", locale) if chat.is_active else t("adm.chat.status_off", locale)
    prompt_tag = html.escape(format_persona_summary_label(chat, locale=locale))
    proactive_mode_disp = html.escape(get_proactive_mode_label(chat.proactive_mode, locale))
    proactive_tag = (
        t("adm.chat.proactive_on", locale, mode=proactive_mode_disp)
        if chat.proactive_enabled
        else t("adm.chat.proactive_off", locale)
    )
    llm_tag = (
        t("adm.chat.llm_custom", locale, model=html.escape(llm_model))
        if llm_model
        else t("adm.chat.llm_global", locale)
    )
    raw_bot_id = getattr(chat, "bot_id", None)
    assigned_bot_id = (
        raw_bot_id if isinstance(raw_bot_id, int) and not isinstance(raw_bot_id, bool) else None
    )
    bot_id_disp = html.escape(bot_manager.format_bot_label(assigned_bot_id, locale=locale))
    safe_title = html.escape(chat.title or t("common.unknown_group", locale))
    safe_tz = html.escape(str(chat.timezone))
    safe_lang = html.escape(_format_chat_lang_display(chat, locale, short=True))
    safe_source = html.escape(str(chat.ingestion_source))
    tts_tag = t("adm.chat.tts_on", locale) if tts_enabled else t("adm.chat.tts_off", locale)
    lines = [
        t("adm.chat.title", locale),
        f"<b>{safe_title}</b> (<code>{chat.chat_id}</code>)\n",
        t("adm.chat.line_status", locale, active=active_tag, bot=bot_id_disp),
        t("adm.chat.line_env", locale, tz=safe_tz, lang=safe_lang, source=safe_source),
        t("adm.chat.line_persona_llm", locale, persona=prompt_tag, llm=llm_tag),
        t("adm.chat.line_proactive_tts", locale, proactive=proactive_tag, tts=tts_tag),
    ]
    if mem_stats is not None:
        msg_raw = mem_stats.get("message_count", 0)
        chunk_raw = mem_stats.get("chunk_count", 0)
        msg_disp = f"~{msg_raw:,}" if mem_stats.get("message_count_estimated") else f"{msg_raw:,}"
        chunk_disp = f"~{chunk_raw:,}" if mem_stats.get("chunk_count_estimated") else f"{chunk_raw:,}"
        lines.append(t("adm.chat.line_memory", locale, msgs=msg_disp, chunks=chunk_disp))
    if flow_stats is not None:
        lines.append(
            t("adm.chat.line_flow", locale, summary=_format_flow_summary(chat, flow_stats, locale))
        )
    return "\n".join(lines)


async def _get_chat_menu_bundle(
    session_factory: SessionFactory,
    chat_id: int,
    repo: ChatRepository,
    redis_client: aioredis.Redis | None = None,
    chat=None,
    *,
    locale: str | None = None,
) -> tuple:
    """组装群组设置面板所需数据，返回 (chat, 面板文本, 按群主模型名称, tts_enabled, report_cfg)。"""
    async with session_factory() as session:
        chat = chat or await repo.get_chat(session, chat_id)
        if not chat:
            return None, None, None, False, None
        mem_stats = await repo.get_chat_message_counts(session, chat_id, prefer_estimate=True)
        llm_cfg = await repo.get_llm_config(session, chat_id)
        llm_model = (
            llm_cfg.main_model.display_name
            if isinstance(llm_cfg, ChatLLMConfig) and llm_cfg.main_model
            else None
        )
        raw_tts_cfg = await default_tts_repo.get_chat_config(session, chat_id)
        tts_enabled = bool(isinstance(raw_tts_cfg, ChatTTSConfig) and raw_tts_cfg.enabled)
        raw_rpt_cfg = await default_report_repo.get_config(session, chat_id)
        report_cfg = raw_rpt_cfg if isinstance(raw_rpt_cfg, ChatReportConfig) else None
    try:
        from . import keyboards as _kb

        r = redis_client or get_redis_client()
        flow_stats = await _kb.get_flow_control_stats(
            r, chat_id, session_factory=session_factory, timezone_str=chat.timezone
        )
    except Exception:
        flow_stats = None
    text = _render_chat_menu_text(
        chat,
        mem_stats=mem_stats,
        flow_stats=flow_stats,
        llm_model=llm_model,
        tts_enabled=tts_enabled,
        locale=locale,
    )
    return chat, text, llm_model, tts_enabled, report_cfg


def _build_chat_menu_keyboard(
    chat,
    llm_model: str | None = None,
    tts_enabled: bool = False,
    *,
    report_cfg: ChatReportConfig | None = None,
    locale: str | None = None,
) -> InlineKeyboardMarkup:
    """构建精简后的群组设置首页键盘（6 行、11 按钮，低频项下沉至二级子面板）。"""
    cid = chat.chat_id
    active_btn = (
        t("adm.chat.btn.active_on", locale)
        if chat.is_active
        else t("adm.chat.btn.active_off", locale)
    )
    persona_state = resolve_chat_persona(chat)
    if persona_state.mode == "custom":
        prompt_btn_text = t("adm.chat.btn.persona_custom", locale)
    elif persona_state.mode == "preset" and persona_state.preset_name:
        prompt_btn_text = t(
            "adm.chat.btn.persona_preset", locale, name=truncate_label(persona_state.preset_name, 10)
        )
    else:
        prompt_btn_text = t("adm.chat.btn.persona_default", locale)
    prompt_btn = InlineKeyboardButton(text=prompt_btn_text, callback_data=f"adm:promptmenu:{cid}")
    llm_btn_text = (
        t("adm.chat.btn.llm_custom", locale) if llm_model else t("adm.chat.btn.llm_global", locale)
    )
    if chat.proactive_enabled:
        short_key = f"adm.pro.short.{chat.proactive_mode}"
        short_mode = (
            t(short_key, locale)
            if chat.proactive_mode in ("all", "utility_only", "banter_only")
            else t("adm.pro.short.fallback", locale)
        )
        pro_btn_text = t("adm.chat.btn.pro_on", locale, mode=short_mode)
    else:
        pro_btn_text = t("adm.chat.btn.pro_off", locale)

    mem_short = get_memory_mode_label(
        getattr(chat, "user_memory_mode", None), locale, short=True
    )
    rpt_short = format_report_summary_short(report_cfg, locale)
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=active_btn, callback_data=f"adm:toggle_active:{cid}"),
                InlineKeyboardButton(text=t("adm.btn.proxy", locale), callback_data=f"proxy_chat:{cid}"),
            ],
            [
                prompt_btn,
                InlineKeyboardButton(text=llm_btn_text, callback_data=f"adm:llmmenu:{cid}"),
            ],
            [
                InlineKeyboardButton(text=pro_btn_text, callback_data=f"adm:promenu:{cid}"),
                InlineKeyboardButton(text=t("adm.chat.btn.flow", locale), callback_data=f"adm:flowmenu:{cid}"),
            ],
            [
                InlineKeyboardButton(
                    text=t("adm.chat.btn.tts_on", locale) if tts_enabled else t("adm.chat.btn.tts_off", locale),
                    callback_data=f"adm:ttsmenu:{cid}",
                ),
                InlineKeyboardButton(
                    text=t("adm.chat.btn.umem", locale, mode=mem_short),
                    callback_data=f"adm:umem:{cid}",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=t("adm.chat.btn.report", locale, status=rpt_short),
                    callback_data=f"adm:rpt:{cid}",
                ),
                InlineKeyboardButton(text=t("adm.chat.btn.basic", locale), callback_data=f"adm:basic:{cid}"),
            ],
            [
                InlineKeyboardButton(text=t("adm.btn.back_groups", locale), callback_data="adm:groups"),
            ],
        ]
    )


async def _refresh_chat_menu(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    chat_id: int,
    repo: ChatRepository,
    redis_client: aioredis.Redis | None = None,
    *,
    locale: str | None = None,
) -> bool:
    """操作完成后原地刷新群组设置面板；群组不存在时已弹窗提示并返回 False。"""
    eff_locale = locale or resolve_admin_locale(callback)
    chat, text, llm_model, tts_enabled, report_cfg = await _get_chat_menu_bundle(
        session_factory, chat_id, repo, redis_client, locale=eff_locale
    )
    if not chat:
        await callback.answer(
            t("common.alert.chat_not_found", eff_locale, chat_id=chat_id), show_alert=True
        )
        return False
    await _edit_panel(
        callback,
        text,
        _build_chat_menu_keyboard(
            chat,
            llm_model=llm_model,
            tts_enabled=tts_enabled,
            report_cfg=report_cfg,
            locale=eff_locale,
        ),
        is_html=True,
    )
    return True


async def _load_basic_settings_parts(
    session_factory: SessionFactory,
    chat_id: int,
    repo: ChatRepository,
    *,
    locale: str | None = None,
) -> tuple:
    """读取群组及负责 Bot 显示名称，返回 (chat, 文本, 键盘)。"""
    async with session_factory() as session:
        chat = await repo.get_chat(session, chat_id)
        if not chat:
            return None, None, None
    assigned_id = getattr(chat, "bot_id", None)
    bot_label = (
        bot_manager.format_bot_label(assigned_id, locale=locale)
        if isinstance(assigned_id, int) and not isinstance(assigned_id, bool)
        else None
    )
    return (
        chat,
        _render_basic_settings_text(chat, bot_label=bot_label, locale=locale),
        _build_basic_settings_keyboard(chat, bot_label=bot_label, locale=locale),
    )


async def _refresh_basic_settings(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    chat_id: int,
    repo: ChatRepository,
    *,
    locale: str | None = None,
) -> bool:
    """原地刷新「⚙️ 基础设置」二级子面板；群组不存在时已弹窗提示并返回 False。"""
    eff_locale = locale or resolve_admin_locale(callback)
    chat, text, kb = await _load_basic_settings_parts(
        session_factory, chat_id, repo, locale=eff_locale
    )
    if not chat:
        await callback.answer(
            t("common.alert.chat_not_found", eff_locale, chat_id=chat_id), show_alert=True
        )
        return False
    await _edit_panel(callback, text, kb, is_html=True)
    return True
