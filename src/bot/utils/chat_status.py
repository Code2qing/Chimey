import logging
from collections.abc import Callable
from typing import Any

import redis.asyncio as aioredis
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.repositories import chat_repo as default_chat_repo
from src.db.session import async_session_factory

logger = logging.getLogger("memoflow.chat_status")


async def is_chat_active(
    redis_client: aioredis.Redis,
    chat_id: int,
    session: AsyncSession | None = None,
) -> bool:
    """检查群组是否激活（优先读取 Redis 缓存，未命中回源 DB 并回填缓存）"""
    cache_key = f"tg:chat:{chat_id}:is_active"
    try:
        cached = await redis_client.get(cache_key)
        if cached is not None:
            if isinstance(cached, bytes):
                cached = cached.decode("utf-8")
            return cached in ("1", "true", "True")
    except Exception:
        pass

    # Cache miss: 回源 DB
    if session is not None:
        try:
            chat = await default_chat_repo.get_chat(session, chat_id)
            active = chat.is_active if chat else False
            try:
                await redis_client.set(cache_key, "1" if active else "0")
            except Exception:
                pass
            return active
        except Exception:
            return False

    try:
        async with async_session_factory() as local_session:
            chat = await default_chat_repo.get_chat(local_session, chat_id)
            active = chat.is_active if chat else False
            try:
                await redis_client.set(cache_key, "1" if active else "0")
            except Exception:
                pass
            return active
    except Exception:
        return False


async def set_chat_active(
    redis_client: aioredis.Redis,
    session: AsyncSession,
    chat_id: int,
    is_active: bool,
    title: str = "Telegram Group",
) -> None:
    """更新群组激活状态并同步写入 Redis 缓存"""
    await default_chat_repo.update_is_active(
        session, chat_id=chat_id, is_active=is_active, title=title
    )
    cache_key = f"tg:chat:{chat_id}:is_active"
    await redis_client.set(cache_key, "1" if is_active else "0")


async def is_chat_proactive_enabled(
    redis_client: aioredis.Redis,
    chat_id: int,
    session: AsyncSession | None = None,
) -> bool:
    """检查群组是否开启了主动交互功能 (优先读取 Redis，缓存未命中回源 DB)"""
    cache_key = f"tg:chat:{chat_id}:proactive_enabled"
    try:
        cached = await redis_client.get(cache_key)
        if cached is not None:
            if isinstance(cached, bytes):
                cached = cached.decode("utf-8")
            return cached in ("1", "true", "True")
    except Exception:
        pass

    if session is not None:
        try:
            chat = await default_chat_repo.get_chat(session, chat_id)
            enabled = chat.proactive_enabled if chat else False
            try:
                await redis_client.set(cache_key, "1" if enabled else "0")
            except Exception:
                pass
            return enabled
        except Exception:
            return False

    try:
        async with async_session_factory() as local_session:
            chat = await default_chat_repo.get_chat(local_session, chat_id)
            enabled = chat.proactive_enabled if chat else False
            try:
                await redis_client.set(cache_key, "1" if enabled else "0")
            except Exception:
                pass
            return enabled
    except Exception:
        return False


async def get_chat_proactive_mode(
    redis_client: aioredis.Redis,
    chat_id: int,
    session: AsyncSession | None = None,
) -> str:
    """获取群组主动交互工作模式 (all, utility_only, banter_only)"""
    cache_key = f"tg:chat:{chat_id}:proactive_mode"
    try:
        cached = await redis_client.get(cache_key)
        if cached is not None:
            return cached.decode("utf-8") if isinstance(cached, bytes) else str(cached)
    except Exception:
        pass

    if session is not None:
        try:
            chat = await default_chat_repo.get_chat(session, chat_id)
            mode = chat.proactive_mode if chat else "all"
            try:
                await redis_client.set(cache_key, mode)
            except Exception:
                pass
            return mode
        except Exception:
            return "all"

    try:
        async with async_session_factory() as local_session:
            chat = await default_chat_repo.get_chat(local_session, chat_id)
            mode = chat.proactive_mode if chat else "all"
            try:
                await redis_client.set(cache_key, mode)
            except Exception:
                pass
            return mode
    except Exception:
        return "all"


async def set_chat_proactive_config(
    redis_client: aioredis.Redis,
    session: AsyncSession,
    chat_id: int,
    title: str = "Telegram Group",
    chat_repo: Any | None = None,
    **kwargs: Any,
) -> None:
    """更新群组主动交互配置并同步刷新 Redis 缓存"""
    repo = chat_repo or default_chat_repo
    await repo.update_proactive_config(session, chat_id=chat_id, title=title, **kwargs)
    pipe = redis_client.pipeline()
    if "proactive_enabled" in kwargs:
        pipe.set(
            f"tg:chat:{chat_id}:proactive_enabled",
            "1" if kwargs["proactive_enabled"] else "0",
        )
    if "proactive_mode" in kwargs:
        pipe.set(f"tg:chat:{chat_id}:proactive_mode", str(kwargs["proactive_mode"]))
    await pipe.execute()


async def _query_chat_bot_id_from_db(
    chat_id: int, session: AsyncSession | None = None
) -> int | None:
    """从数据库查询指定群组绑定的 bot_id"""
    try:
        if session is not None:
            chat = await default_chat_repo.get_chat(session, chat_id)
            return chat.bot_id if chat else None
        async with async_session_factory() as local_session:
            chat = await default_chat_repo.get_chat(local_session, chat_id)
            return chat.bot_id if chat else None
    except Exception:
        return None


async def _persist_chat_bot_id(
    chat_id: int,
    bot_id: int,
    title: str = "Telegram Group",
    session: AsyncSession | None = None,
) -> None:
    """持久化群组绑定关系至数据库，失败时安全回滚当前 Session"""
    try:
        if session is not None:
            await default_chat_repo.update_bot_id(session, chat_id, bot_id, title=title)
            await session.commit()
            return
        async with async_session_factory() as local_session:
            await default_chat_repo.update_bot_id(local_session, chat_id, bot_id, title=title)
            await local_session.commit()
    except Exception as e:
        logger.warning("持久化群组绑定关系失败 (chat_id: %s, bot_id: %s): %s", chat_id, bot_id, e)
        if session is not None:
            try:
                await session.rollback()
            except Exception:
                pass


async def get_or_elect_chat_bot(
    redis_client: aioredis.Redis,
    chat_id: int,
    current_bot_id: int,
    session: AsyncSession | None = None,
    title: str = "Telegram Group",
    is_active_fn: Callable[[int], bool] | None = None,
) -> int:
    """获取负责该群的 Bot ID；若尚未分配或已分配 Bot 失效，通过 SETNX 原子竞选并写透 DB"""
    cache_key = f"tg:chat:{chat_id}:bot_id"
    try:
        cached = await redis_client.get(cache_key)
        if cached is not None:
            val = cached.decode("utf-8") if isinstance(cached, bytes) else str(cached)
            if val.isdigit():
                bid = int(val)
                if is_active_fn is None or is_active_fn(bid):
                    return bid
                await redis_client.delete(cache_key)
    except Exception:
        pass

    db_bot_id = await _query_chat_bot_id_from_db(chat_id, session)
    if db_bot_id is not None:
        if is_active_fn is None or is_active_fn(db_bot_id):
            try:
                await redis_client.set(cache_key, str(db_bot_id))
            except Exception:
                pass
            return db_bot_id

    # 全新群组或失效重选：通过 SETNX 原子竞选确立主负责 Bot，杜绝双 Bot 争抢
    try:
        won = await redis_client.set(cache_key, str(current_bot_id), nx=True)
        if won:
            await _persist_chat_bot_id(chat_id, current_bot_id, title, session)
            return current_bot_id
        winner = await redis_client.get(cache_key)
        if winner is not None:
            val = winner.decode("utf-8") if isinstance(winner, bytes) else str(winner)
            if val.isdigit():
                bid = int(val)
                if is_active_fn is None or is_active_fn(bid):
                    return bid
    except Exception:
        pass

    return current_bot_id


async def set_chat_assigned_bot_id(
    redis_client: aioredis.Redis,
    session: AsyncSession,
    chat_id: int,
    bot_id: int | None,
    title: str = "Telegram Group",
) -> None:
    """设置群组绑定的 Bot ID 并刷新 Redis 缓存"""
    await default_chat_repo.update_bot_id(session, chat_id=chat_id, bot_id=bot_id, title=title)
    cache_key = f"tg:chat:{chat_id}:bot_id"
    if bot_id is not None:
        await redis_client.set(cache_key, str(bot_id))
    else:
        await redis_client.delete(cache_key)
