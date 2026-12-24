import inspect
import json
import logging
from collections.abc import Callable
from dataclasses import asdict
from typing import Any

import redis.asyncio as aioredis

from src.bot.utils.proactive_snapshot import (
    DEFAULT_PROACTIVE_BANTER_DELAY_SECONDS,
    DEFAULT_PROACTIVE_COOLDOWN_BANTER,
    DEFAULT_PROACTIVE_COOLDOWN_UTILITY,
    DEFAULT_PROACTIVE_MAX_DAILY_BANTER,
    DEFAULT_PROACTIVE_MIN_MESSAGE_GAP,
    DEFAULT_PROACTIVE_UTILITY_DELAY_SECONDS,
    DEFAULT_PROACTIVE_VELOCITY_MSG_THRESHOLD,
    DEFAULT_PROACTIVE_VELOCITY_USER_THRESHOLD,
    DEFAULT_PROACTIVE_VELOCITY_WINDOW_SECONDS,
    ChatProactiveSnapshot,
)
from src.db.repositories import chat_repo as default_chat_repo
from src.db.session import SessionFactory, async_session_factory

logger = logging.getLogger("chimey.chat_status")

CHAT_CACHE_TTL_SECONDS = 3600

__all__ = [
    "CHAT_CACHE_TTL_SECONDS",
    "DEFAULT_PROACTIVE_BANTER_DELAY_SECONDS",
    "DEFAULT_PROACTIVE_COOLDOWN_BANTER",
    "DEFAULT_PROACTIVE_COOLDOWN_UTILITY",
    "DEFAULT_PROACTIVE_MAX_DAILY_BANTER",
    "DEFAULT_PROACTIVE_MIN_MESSAGE_GAP",
    "DEFAULT_PROACTIVE_UTILITY_DELAY_SECONDS",
    "DEFAULT_PROACTIVE_VELOCITY_MSG_THRESHOLD",
    "DEFAULT_PROACTIVE_VELOCITY_USER_THRESHOLD",
    "DEFAULT_PROACTIVE_VELOCITY_WINDOW_SECONDS",
    "ChatProactiveSnapshot",
]


async def _read_redis_str(redis_client: aioredis.Redis, cache_key: str) -> str | None:
    """安全读取 Redis 字符串值，失败或未命中时返回 None"""
    try:
        cached = await redis_client.get(cache_key)
    except Exception:
        return None
    if cached is None:
        return None
    return cached.decode("utf-8") if isinstance(cached, bytes) else str(cached)


async def _write_redis_str(redis_client: aioredis.Redis, cache_key: str, value: str) -> None:
    """安全回填 Redis 缓存（带 TTL），容忍缓存写入失败"""
    try:
        await redis_client.set(cache_key, value, ex=CHAT_CACHE_TTL_SECONDS)
    except Exception:
        pass


async def sync_redis_cache_value(
    redis_client: aioredis.Redis, cache_key: str, value: str | None
) -> None:
    """事务提交后同步状态缓存（带 TTL）；写入失败时尽力删除旧缓存防脏读。"""
    try:
        if value is not None:
            await redis_client.set(cache_key, value, ex=CHAT_CACHE_TTL_SECONDS)
        else:
            await redis_client.delete(cache_key)
    except Exception as exc:
        logger.warning("同步群状态 Redis 缓存失败 (%s): %s", cache_key, exc)
        try:
            await redis_client.delete(cache_key)
        except Exception:
            pass


async def _load_chat_field_from_db(
    chat_id: int,
    extractor: Callable[[Any], str],
    session_factory: SessionFactory | None,
) -> str | None:
    """开启短只读会话查询 Chat 并提取字符串属性，失败返回 None"""
    factory = session_factory or async_session_factory
    try:
        async with factory() as session:
            chat = await default_chat_repo.get_chat(session, chat_id)
            if inspect.iscoroutine(chat):
                chat.close()
                return None
            return extractor(chat)
    except Exception:
        return None


async def _get_cached_or_db_str(
    redis_client: aioredis.Redis,
    cache_key: str,
    chat_id: int,
    default: str,
    extractor: Callable[[Any], str],
    session_factory: SessionFactory | None,
) -> str:
    """优先读 Redis，未命中则开短会话查 DB 并在关闭会话后回填缓存"""
    cached = await _read_redis_str(redis_client, cache_key)
    if cached is not None:
        return cached
    loaded = await _load_chat_field_from_db(chat_id, extractor, session_factory)
    if loaded is None:
        return default
    await _write_redis_str(redis_client, cache_key, loaded)
    return loaded


async def is_chat_active(
    redis_client: aioredis.Redis,
    chat_id: int,
    session_factory: SessionFactory | None = None,
) -> bool:
    """检查群组是否激活（优先读取 Redis 缓存，未命中回源 DB 并回填缓存）"""
    val = await _get_cached_or_db_str(
        redis_client,
        f"tg:chat:{chat_id}:is_active",
        chat_id,
        "0",
        lambda chat: "1" if (chat and chat.is_active) else "0",
        session_factory,
    )
    return val in ("1", "true", "True")


async def set_chat_active(
    redis_client: aioredis.Redis,
    session_factory: SessionFactory | None,
    chat_id: int,
    is_active: bool,
    title: str | None = "Telegram Group",
    chat_repo: Any = default_chat_repo,
) -> None:
    """更新群组激活状态并在事务提交后同步写入 Redis 缓存"""
    factory = session_factory or async_session_factory
    async with factory.begin() as session:
        if title is None:
            await chat_repo.update_is_active(session, chat_id=chat_id, is_active=is_active)
        else:
            await chat_repo.update_is_active(session, chat_id=chat_id, is_active=is_active, title=title)
    await sync_redis_cache_value(
        redis_client, f"tg:chat:{chat_id}:is_active", "1" if is_active else "0"
    )
    await invalidate_chat_proactive_config(redis_client, chat_id)


async def set_chat_ingestion_source(
    redis_client: aioredis.Redis,
    session_factory: SessionFactory | None,
    chat_id: int,
    source: str,
    chat_repo: Any = default_chat_repo,
) -> None:
    """更新群组消息导入源并在事务提交后同步写入 Redis 缓存"""
    factory = session_factory or async_session_factory
    async with factory.begin() as session:
        await chat_repo.update_ingestion_source(session, chat_id=chat_id, source=source)
    await sync_redis_cache_value(redis_client, f"tg:chat:{chat_id}:source", source)


async def is_chat_proactive_enabled(
    redis_client: aioredis.Redis,
    chat_id: int,
    session_factory: SessionFactory | None = None,
) -> bool:
    """检查群组是否开启了主动交互功能 (优先读取 Redis，缓存未命中回源 DB)"""
    val = await _get_cached_or_db_str(
        redis_client,
        f"tg:chat:{chat_id}:proactive_enabled",
        chat_id,
        "0",
        lambda chat: "1" if (chat and chat.proactive_enabled) else "0",
        session_factory,
    )
    return val in ("1", "true", "True")


async def get_chat_proactive_mode(
    redis_client: aioredis.Redis,
    chat_id: int,
    session_factory: SessionFactory | None = None,
) -> str:
    """获取群组主动交互工作模式 (all, utility_only, banter_only)"""
    return await _get_cached_or_db_str(
        redis_client,
        f"tg:chat:{chat_id}:proactive_mode",
        chat_id,
        "all",
        lambda chat: chat.proactive_mode if chat else "all",
        session_factory,
    )


async def get_chat_proactive_config(
    redis_client: aioredis.Redis,
    chat_id: int,
    session_factory: SessionFactory | None = None,
    chat_repo: Any = default_chat_repo,
) -> ChatProactiveSnapshot:
    """获取群主动交互配置快照（优先读 Redis 缓存，未命中回源 DB 并回填）。"""
    cache_key = f"tg:chat:{chat_id}:proactive_cfg"
    cached = await _read_redis_str(redis_client, cache_key)
    if cached:
        try:
            snap = ChatProactiveSnapshot.from_cached_dict(json.loads(cached))
            if snap is not None:
                return snap
        except Exception:
            pass
    factory = session_factory or async_session_factory
    try:
        async with factory() as session:
            chat = await chat_repo.get_chat(session, chat_id)
    except Exception:
        chat = None
    if chat is not None:
        snap = ChatProactiveSnapshot.from_chat(chat)
        await _write_redis_str(redis_client, cache_key, json.dumps(asdict(snap), ensure_ascii=False))
        return snap
    # 测试环境或 DB 尚未初始化时，尽量读取单键缓存兼容
    return ChatProactiveSnapshot(
        is_active=await is_chat_active(redis_client, chat_id, session_factory=session_factory),
        proactive_enabled=await is_chat_proactive_enabled(
            redis_client, chat_id, session_factory=session_factory
        ),
        proactive_mode=await get_chat_proactive_mode(
            redis_client, chat_id, session_factory=session_factory
        ),
        quiet_hours=None,
        language=await get_chat_language(redis_client, chat_id, session_factory=session_factory),
    )


async def invalidate_chat_proactive_config(
    redis_client: aioredis.Redis, chat_id: int
) -> None:
    """失效指定群组的主动配置快照缓存。"""
    await sync_redis_cache_value(redis_client, f"tg:chat:{chat_id}:proactive_cfg", None)


async def _sync_redis_cache_batch(
    redis_client: aioredis.Redis, chat_id: int, updates: dict[str, str]
) -> None:
    """批量写入带 TTL 的群状态缓存；失败时尽力清理对应旧键防脏读。"""
    if not updates:
        return
    try:
        pipe = redis_client.pipeline()
        for k, v in updates.items():
            pipe.set(k, v, ex=CHAT_CACHE_TTL_SECONDS)
        await pipe.execute()
    except Exception as exc:
        logger.warning("同步主动交互 Redis 缓存失败 (chat=%s): %s", chat_id, exc)
        try:
            await redis_client.delete(*updates.keys())
        except Exception:
            pass


async def set_chat_proactive_config(
    redis_client: aioredis.Redis,
    session_factory: SessionFactory | None,
    chat_id: int,
    title: str = "Telegram Group",
    chat_repo: Any = default_chat_repo,
    reset_neg_feedback: bool = False,
    **kwargs: Any,
) -> None:
    """更新群组主动交互配置并在事务提交后同步刷新 Redis 缓存"""
    factory = session_factory or async_session_factory
    async with factory.begin() as session:
        if reset_neg_feedback:
            await chat_repo.reset_negative_feedback(session, chat_id)
        await chat_repo.update_proactive_config(session, chat_id=chat_id, title=title, **kwargs)
    updates: dict[str, str] = {}
    if "proactive_enabled" in kwargs:
        updates[f"tg:chat:{chat_id}:proactive_enabled"] = (
            "1" if kwargs["proactive_enabled"] else "0"
        )
    if "proactive_mode" in kwargs:
        updates[f"tg:chat:{chat_id}:proactive_mode"] = str(kwargs["proactive_mode"])
    await _sync_redis_cache_batch(redis_client, chat_id, updates)
    await invalidate_chat_proactive_config(redis_client, chat_id)


async def _query_chat_bot_id_from_db(
    chat_id: int,
    session_factory: SessionFactory | None = None,
) -> int | None:
    """从数据库查询指定群组绑定的 bot_id"""
    factory = session_factory or async_session_factory
    try:
        async with factory() as session:
            chat = await default_chat_repo.get_chat(session, chat_id)
            return chat.bot_id if chat else None
    except Exception:
        return None


async def _persist_chat_bot_id(
    chat_id: int,
    bot_id: int,
    title: str = "Telegram Group",
    session_factory: SessionFactory | None = None,
) -> None:
    """持久化群组绑定关系至数据库，使用独立短写事务并在失败时自动回滚"""
    factory = session_factory or async_session_factory
    try:
        async with factory.begin() as session:
            await default_chat_repo.update_bot_id(session, chat_id, bot_id, title=title)
    except Exception as e:
        logger.warning("持久化群组绑定关系失败 (chat_id: %s, bot_id: %s): %s", chat_id, bot_id, e)


async def _read_valid_cached_bot_id(
    redis_client: aioredis.Redis,
    cache_key: str,
    is_active_fn: Callable[[int], bool] | None,
) -> int | None:
    """读取并校验 Redis 缓存中的负责 Bot ID；失效时自动清退旧键"""
    val = await _read_redis_str(redis_client, cache_key)
    if val is None or not val.isdigit():
        return None
    bid = int(val)
    if is_active_fn is None or is_active_fn(bid):
        return bid
    try:
        await redis_client.delete(cache_key)
    except Exception:
        pass
    return None


async def _elect_bot_via_redis(
    redis_client: aioredis.Redis,
    cache_key: str,
    chat_id: int,
    current_bot_id: int,
    title: str,
    session_factory: SessionFactory | None,
    is_active_fn: Callable[[int], bool] | None,
) -> int:
    """通过 Redis SETNX 原子竞选主负责 Bot 并异步写透 DB"""
    try:
        won = await redis_client.set(
            cache_key, str(current_bot_id), nx=True, ex=CHAT_CACHE_TTL_SECONDS
        )
        if won:
            await _persist_chat_bot_id(chat_id, current_bot_id, title, session_factory)
            await invalidate_chat_proactive_config(redis_client, chat_id)
            return current_bot_id
        winner = await _read_redis_str(redis_client, cache_key)
        if winner and winner.isdigit():
            bid = int(winner)
            if is_active_fn is None or is_active_fn(bid):
                return bid
    except Exception:
        pass
    return current_bot_id


async def get_or_elect_chat_bot(
    redis_client: aioredis.Redis,
    chat_id: int,
    current_bot_id: int,
    session_factory: SessionFactory | None = None,
    title: str = "Telegram Group",
    is_active_fn: Callable[[int], bool] | None = None,
) -> int:
    """获取负责该群的 Bot ID；若尚未分配或已分配 Bot 失效，通过 SETNX 原子竞选并写透 DB"""
    cache_key = f"tg:chat:{chat_id}:bot_id"
    cached_bid = await _read_valid_cached_bot_id(redis_client, cache_key, is_active_fn)
    if cached_bid is not None:
        return cached_bid

    db_bot_id = await _query_chat_bot_id_from_db(chat_id, session_factory)
    if db_bot_id is not None and (is_active_fn is None or is_active_fn(db_bot_id)):
        await _write_redis_str(redis_client, cache_key, str(db_bot_id))
        return db_bot_id

    return await _elect_bot_via_redis(
        redis_client,
        cache_key,
        chat_id,
        current_bot_id,
        title,
        session_factory,
        is_active_fn,
    )


async def set_chat_assigned_bot_id(
    redis_client: aioredis.Redis,
    session_factory: SessionFactory | None,
    chat_id: int,
    bot_id: int | None,
    title: str = "Telegram Group",
    chat_repo: Any = default_chat_repo,
) -> None:
    """设置群组绑定的 Bot ID 并在事务提交后刷新 Redis 缓存"""
    factory = session_factory or async_session_factory
    async with factory.begin() as session:
        await chat_repo.update_bot_id(
            session, chat_id=chat_id, bot_id=bot_id, title=title
        )
    cache_key = f"tg:chat:{chat_id}:bot_id"
    await sync_redis_cache_value(redis_client, cache_key, str(bot_id) if bot_id is not None else None)
    await invalidate_chat_proactive_config(redis_client, chat_id)


def _extract_chat_language_str(chat: Any) -> str:
    raw = getattr(chat, "language", None) if chat is not None else None
    return raw.strip() if isinstance(raw, str) else ""


async def get_chat_language(
    redis_client: aioredis.Redis,
    chat_id: int,
    session_factory: SessionFactory | None = None,
) -> str | None:
    """获取群组语言覆写（None 表示跟随全局；优先读 Redis，未命中回源 DB）。"""
    val = await _get_cached_or_db_str(
        redis_client,
        f"tg:chat:{chat_id}:language",
        chat_id,
        "",
        _extract_chat_language_str,
        session_factory,
    )
    return val or None


async def set_chat_language(
    redis_client: aioredis.Redis,
    session_factory: SessionFactory | None,
    chat_id: int,
    language: str | None,
    title: str | None = "Telegram Group",
    chat_repo: Any = default_chat_repo,
) -> None:
    """更新群组语言覆写并在事务提交后同步 Redis 缓存。"""
    factory = session_factory or async_session_factory
    async with factory.begin() as session:
        if title is None:
            await chat_repo.update_language(session, chat_id=chat_id, language=language)
        else:
            await chat_repo.update_language(
                session, chat_id=chat_id, language=language, title=title
            )
    await sync_redis_cache_value(
        redis_client, f"tg:chat:{chat_id}:language", language if language else ""
    )
    await invalidate_chat_proactive_config(redis_client, chat_id)
