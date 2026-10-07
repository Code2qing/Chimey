import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.bot.utils.throttler import (
    AgentExecutionGuard,
    _resolve_chat_flow_control,
    rate_limit_and_lock,
)

SEM_KEY = "tg:sem:chat:123"


@pytest.mark.asyncio
async def test_agent_execution_guard_normal_allowed(fake_redis):
    chat_id = 123
    user_id = 456

    guard = AgentExecutionGuard(fake_redis, chat_id, user_id)

    async with guard:
        assert guard.allowed is True
        assert guard.reject_reason is None
        # 验证信号量 permit 已在 Redis ZSET 中占用
        permits = fake_redis.sorted_sets.get(SEM_KEY, {})
        assert len(permits) == 1

    # 退出上下文管理器后，permit 已被释放
    permits = fake_redis.sorted_sets.get(SEM_KEY, {})
    assert len(permits) == 0


@pytest.mark.asyncio
async def test_agent_execution_guard_semaphore_default_two(fake_redis):
    """默认并发数为 2：前两个放行，第三个被拒"""
    chat_id = 123
    guards = [AgentExecutionGuard(fake_redis, chat_id, 456 + i) for i in range(3)]

    async with guards[0]:
        assert guards[0].allowed is True
        async with guards[1]:
            assert guards[1].allowed is True
            async with guards[2]:
                assert guards[2].allowed is False
                assert "已达上限" in guards[2].reject_reason


@pytest.mark.asyncio
async def test_agent_execution_guard_semaphore_custom_one(fake_redis):
    """max_concurrency=1 时退化为旧二元锁行为"""
    chat_id = 123
    guard1 = AgentExecutionGuard(fake_redis, chat_id, 456, max_concurrency=1)
    guard2 = AgentExecutionGuard(fake_redis, chat_id, 789, max_concurrency=1)

    async with guard1:
        assert guard1.allowed is True
        async with guard2:
            assert guard2.allowed is False
            assert "已达上限" in guard2.reject_reason


@pytest.mark.asyncio
async def test_agent_execution_guard_semaphore_released_on_exit(fake_redis):
    """permit 释放后，新的 guard 可重新占用"""
    chat_id = 123
    async with AgentExecutionGuard(fake_redis, chat_id, 456, max_concurrency=1):
        pass
    guard2 = AgentExecutionGuard(fake_redis, chat_id, 789, max_concurrency=1)
    async with guard2:
        assert guard2.allowed is True


@pytest.mark.asyncio
async def test_agent_execution_guard_daily_limit(fake_redis):
    """群级 24h 窗口：daily_limit=1 时第二次被拒"""
    chat_id = 123
    guard1 = AgentExecutionGuard(fake_redis, chat_id, 456, daily_limit=1)
    guard2 = AgentExecutionGuard(fake_redis, chat_id, 789, daily_limit=1)

    async with guard1:
        assert guard1.allowed is True
    async with guard2:
        assert guard2.allowed is False
        assert "24 小时内问答次数已达上限" in guard2.reject_reason


@pytest.mark.asyncio
async def test_agent_execution_guard_daily_limit_zero_disables(fake_redis):
    """daily_limit=0 表示禁用本群问答：直接拒绝"""
    guard = AgentExecutionGuard(fake_redis, 123, 456, daily_limit=0)
    async with guard:
        assert guard.allowed is False
        assert "24 小时内问答次数已达上限" in guard.reject_reason


@pytest.mark.asyncio
async def test_agent_execution_guard_rate_limit_exceeded(fake_redis):
    chat_id = 123
    user_id = 456

    # 模拟该用户在滑动窗口内已达到上限
    guard = AgentExecutionGuard(fake_redis, chat_id, user_id, rate_limit_count=1)

    # 模拟 redis pipeline execute 返回的计数 >= rate_limit_count
    fake_pipe = fake_redis.pipeline()
    fake_pipe.execute.return_value = [0, 5, 1, True]
    fake_redis.pipeline = lambda: fake_pipe

    async with guard:
        assert guard.allowed is False
        assert "您提问过于频繁" in guard.reject_reason


@pytest.mark.asyncio
async def test_resolve_chat_flow_control_defaults():
    """无 session 时回退默认值"""
    max_c, daily = await _resolve_chat_flow_control({}, 123)
    assert (max_c, daily) == (2, 60)


@pytest.mark.asyncio
async def test_resolve_chat_flow_control_no_repo_in_kwargs_uses_default_repo(monkeypatch):
    """生产环境 aiogram DI 不注入 chat_repo：仅凭 session 也必须经 default_chat_repo 读到群配置。

    回归测试：此前实现中 chat_repo=None 直接回退默认值，导致按群配置永远不生效。
    """
    import src.bot.utils.throttler as throttler_mod

    chat = MagicMock()
    chat.agent_max_concurrency = 3
    chat.agent_daily_limit = 1
    repo = MagicMock()
    repo.get_chat = AsyncMock(return_value=chat)
    monkeypatch.setattr(throttler_mod, "default_chat_repo", repo)

    # kwargs 里只有 session（生产环境真实情况），没有 chat_repo
    max_c, daily = await _resolve_chat_flow_control({"session": MagicMock()}, 123)
    assert (max_c, daily) == (3, 1)
    repo.get_chat.assert_called_once()


@pytest.mark.asyncio
async def test_resolve_chat_flow_control_from_db():
    """从 DB 读取群配置"""
    chat = MagicMock()
    chat.agent_max_concurrency = 5
    chat.agent_daily_limit = 100
    repo = MagicMock()
    repo.get_chat = AsyncMock(return_value=chat)

    max_c, daily = await _resolve_chat_flow_control(
        {"session": MagicMock(), "chat_repo": repo}, 123
    )
    assert (max_c, daily) == (5, 100)


@pytest.mark.asyncio
async def test_resolve_chat_flow_control_db_error_fail_open():
    """DB 异常时 fail-open 回退默认值"""
    repo = MagicMock()
    repo.get_chat = AsyncMock(side_effect=RuntimeError("db down"))

    max_c, daily = await _resolve_chat_flow_control(
        {"session": MagicMock(), "chat_repo": repo}, 123
    )
    assert (max_c, daily) == (2, 60)


@pytest.mark.asyncio
async def test_rate_limit_and_lock_decorator_success(fake_redis):
    """测试 @rate_limit_and_lock 装饰器正常放行"""
    mock_func = AsyncMock(return_value="executed")
    decorated = rate_limit_and_lock(redis_client=fake_redis)(mock_func)

    msg = MagicMock()
    msg.chat.id = 999
    msg.from_user.id = 888

    res = await decorated(msg)
    assert res == "executed"
    mock_func.assert_called_once_with(msg)

    # 退出后信号量 permit 被释放
    permits = fake_redis.sorted_sets.get("tg:sem:chat:999", {})
    assert len(permits) == 0


@pytest.mark.asyncio
async def test_rate_limit_and_lock_decorator_rejected(fake_redis):
    """测试 @rate_limit_and_lock 装饰器信号量占满时被拦截，目标函数不执行"""
    mock_func = AsyncMock(return_value="executed")
    decorated = rate_limit_and_lock(redis_client=fake_redis)(mock_func)

    # 预占满信号量（默认 2 并发）
    sem_key = "tg:sem:chat:999"
    fake_redis.sorted_sets[sem_key] = {"tok1": 9999999999.0, "tok2": 9999999999.0}

    msg = MagicMock()
    msg.chat.id = 999
    msg.from_user.id = 888
    msg.reply = AsyncMock()

    res = await decorated(msg)
    assert res is None
    # 目标函数被拦截，未被调用
    mock_func.assert_not_called()
    # 给用户回复了等待提示
    msg.reply.assert_called_once()
    assert "已达上限" in msg.reply.call_args[0][0]


@pytest.mark.asyncio
async def test_get_flow_control_stats(fake_redis):
    """流控实时统计：并发占用与 24h 已用计数准确"""
    from src.bot.utils.throttler import get_flow_control_stats

    chat_id = -100999
    # 模拟 1 个在用 permit（未过期）+ 1 个已过期 permit
    now = time.time()
    await fake_redis.zadd(f"tg:sem:chat:{chat_id}", {f"{now + 60}:tok1": now + 60})
    await fake_redis.zadd(f"tg:sem:chat:{chat_id}", {f"{now - 10}:tok0": now - 10})
    # 模拟 24h 窗口内 2 次 + 窗口外 1 次
    await fake_redis.zadd(f"tg:ratelimit:daily:{chat_id}", {f"{now - 100}:m1": now - 100})
    await fake_redis.zadd(f"tg:ratelimit:daily:{chat_id}", {f"{now - 200}:m2": now - 200})
    await fake_redis.zadd(
        f"tg:ratelimit:daily:{chat_id}", {f"{now - 90000}:m0": now - 90000}
    )

    stats = await get_flow_control_stats(fake_redis, chat_id)
    assert stats == {"sem_in_use": 1, "daily_used": 2}
