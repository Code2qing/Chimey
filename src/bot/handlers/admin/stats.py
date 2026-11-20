"""群组统计查看：主动讨论统计（面板内展示）。"""

from typing import Any

import redis.asyncio as aioredis
from aiogram import F
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

from src.bot.filters.admin import SuperAdminFilter
from src.bot.handlers.admin import admin_router
from src.db.redis import get_redis_client
from src.db.repositories import ChatRepository
from src.db.repositories import chat_repo as default_chat_repo
from src.db.session import SessionFactory
from src.services.proactive.state import ProactiveStateManager

from .utils import _edit_panel, _get_chat_or_alert, _parse_cb_chat_id


def _back_to_menu_keyboard(chat_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔙 返回设置", callback_data=f"adm:menu:{chat_id}")]
        ]
    )


async def fetch_proactive_runtime_stats(chat: Any, chat_id: int, r: aioredis.Redis) -> dict[str, Any]:
    """汇总 Redis 中的主动讨论冷却、热度与惩罚状态指标。"""
    state_mgr = ProactiveStateManager(r)
    is_penalty = await state_mgr.is_in_penalty(chat_id)
    in_cd_u, remain_u = await state_mgr.is_in_cooldown(chat_id, "utility", chat.proactive_cooldown_utility)
    in_cd_b, remain_b = await state_mgr.is_in_cooldown(chat_id, "banter", chat.proactive_cooldown_banter)
    msg_counter = int(await r.get(f"tg:proactive:msg_counter:{chat_id}") or 0)
    v_msgs, v_users = await state_mgr.get_recent_velocity_stats(chat_id, window_seconds=120)
    return {
        "is_penalty": is_penalty,
        "in_cd_u": in_cd_u,
        "remain_u": remain_u,
        "in_cd_b": in_cd_b,
        "remain_b": remain_b,
        "msg_counter": msg_counter,
        "v_msgs": v_msgs,
        "v_users": v_users,
    }


async def _build_pstats_text(chat: Any, chat_id: int, r: aioredis.Redis) -> str:
    """汇总 Redis 中的冷却/热度指标并渲染主动讨论状态报告文本。"""
    st = await fetch_proactive_runtime_stats(chat, chat_id, r)
    u_stat = f"⏳冷却中 (剩余 {st['remain_u']}s)" if st["in_cd_u"] else "✅就绪"
    b_stat = f"⏳冷却中 (剩余 {st['remain_b']}s)" if st["in_cd_b"] else "✅就绪"
    return (
        f"📊 **群组 `{chat_id}` 主动讨论状态报告**\n\n"
        f"🏷 **群组名称**：{chat.title}\n"
        f"🔘 **主动讨论开关**：{'🟢 开启' if chat.proactive_enabled else '🔴 关闭'}\n"
        f"🎭 **介入模式**：`{chat.proactive_mode}`\n"
        f"⏱ **实用冷却时间**：{chat.proactive_cooldown_utility}s ({u_stat})\n"
        f"🃏 **幽默冷却时间**：{chat.proactive_cooldown_banter}s ({b_stat})\n"
        f"📏 **发言间隔门槛**：至少 {chat.proactive_min_message_gap} 条真人发言\n"
        f"🎯 **每日幽默上限**：最多 {chat.proactive_max_daily_banter} 次 / 天\n"
        f"🌙 **免打扰时段**：`{chat.proactive_quiet_hours or '无'}`\n"
        f"🚨 **累计负反馈次数**：{chat.proactive_negative_feedback_count}\n"
        f"🚫 **静默惩罚状态**：{'⚠️ 处于惩罚静默中' if st['is_penalty'] else '正常'}\n\n"
        f"📈 **实时活跃度指标**：\n"
        f"- 自上次发言后真实消息：{st['msg_counter']} 条 (当前门槛: {chat.proactive_min_message_gap} 条)\n"
        f"- 最近 2 分钟热度：{st['v_msgs']} 条消息 / {st['v_users']} 位群友"
    )


@admin_router.callback_query(F.data.startswith("adm:pstats:"), SuperAdminFilter())
async def cb_proactive_stats(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    redis_client: aioredis.Redis | None = None,
) -> None:
    """查看群组主动讨论实时统计与配置报告。"""
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer("参数解析失败", show_alert=True)
        return
    chat = await _get_chat_or_alert(callback, session_factory, chat_id, chat_repo)
    if not chat:
        return
    text = await _build_pstats_text(chat, chat_id, redis_client or get_redis_client())
    await _edit_panel(callback, text, _back_to_menu_keyboard(chat_id))
    await callback.answer()
