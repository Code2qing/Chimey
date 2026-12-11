"""主动讨论实时运行指标查询辅助函数。"""

from typing import Any

import redis.asyncio as aioredis

from src.services.proactive.state import ProactiveStateManager


async def fetch_proactive_runtime_stats(chat: Any, chat_id: int, r: aioredis.Redis) -> dict[str, Any]:
    """汇总 Redis 中的主动讨论冷却、热度与惩罚状态指标。"""
    state_mgr = ProactiveStateManager(r)
    is_penalty = await state_mgr.is_in_penalty(chat_id)
    in_cd_u, remain_u = await state_mgr.is_in_cooldown(chat_id, "utility", chat.proactive_cooldown_utility)
    in_cd_b, remain_b = await state_mgr.is_in_cooldown(chat_id, "banter", chat.proactive_cooldown_banter)
    msg_counter = int(await r.get(f"tg:proactive:msg_counter:{chat_id}") or 0)
    raw_win = getattr(chat, "proactive_velocity_window_seconds", 120)
    velocity_window = int(raw_win) if isinstance(raw_win, (int, float)) and not isinstance(raw_win, bool) else 120
    v_msgs, v_users = await state_mgr.get_recent_velocity_stats(chat_id, window_seconds=velocity_window)
    return {
        "is_penalty": is_penalty,
        "in_cd_u": in_cd_u,
        "remain_u": remain_u,
        "in_cd_b": in_cd_b,
        "remain_b": remain_b,
        "msg_counter": msg_counter,
        "v_msgs": v_msgs,
        "v_users": v_users,
        "velocity_window": velocity_window,
    }
