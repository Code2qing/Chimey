"""群组统计查看：记忆统计与主动讨论统计（面板内展示）。"""

import redis.asyncio as aioredis
from aiogram import F
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy.ext.asyncio import AsyncSession

from src.bot.filters.admin import SuperAdminFilter
from src.bot.handlers.admin import admin_router
from src.db.redis import get_redis_client
from src.db.repositories import ChatRepository
from src.db.repositories import chat_repo as default_chat_repo
from src.services.proactive.state import ProactiveStateManager

from .utils import _edit_panel, _get_chat_or_alert, _parse_cb_chat_id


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
