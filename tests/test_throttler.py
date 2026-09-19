from unittest.mock import AsyncMock, MagicMock

import pytest

from src.bot.utils.throttler import AgentExecutionGuard, rate_limit_and_lock


@pytest.mark.asyncio
async def test_agent_execution_guard_normal_allowed(fake_redis):
    chat_id = 123
    user_id = 456

    guard = AgentExecutionGuard(fake_redis, chat_id, user_id)

    async with guard:
        assert guard.allowed is True
        assert guard.reject_reason is None
        # 验证分布式锁已在 Redis 中设置
        lock_val = await fake_redis.get(f"tg:lock:chat:{chat_id}")
        assert lock_val is not None

    # 退出上下文管理器后，分布式锁已被安全释放
    released_val = await fake_redis.get(f"tg:lock:chat:{chat_id}")
    assert released_val is None


@pytest.mark.asyncio
async def test_agent_execution_guard_concurrency_lock_rejected(fake_redis):
    chat_id = 123
    user_id_1 = 456
    user_id_2 = 789

    guard1 = AgentExecutionGuard(fake_redis, chat_id, user_id_1)
    guard2 = AgentExecutionGuard(fake_redis, chat_id, user_id_2)

    async with guard1:
        assert guard1.allowed is True

        # 当 guard1 仍在执行中时，群内另一个提问 guard2 尝试执行
        async with guard2:
            assert guard2.allowed is False
            assert "正在检索思考上一个问题" in guard2.reject_reason


@pytest.mark.asyncio
async def test_agent_execution_guard_rate_limit_exceeded(fake_redis):
    chat_id = 123
    user_id = 456

    # 模拟该用户在滑动窗口内已达到 5 次上限
    guard = AgentExecutionGuard(fake_redis, chat_id, user_id, rate_limit_count=1)

    # 模拟 redis pipeline execute 返回的计数 >= rate_limit_count
    fake_pipe = fake_redis.pipeline()
    fake_pipe.execute.return_value = [0, 5, 1, True]
    fake_redis.pipeline = lambda: fake_pipe

    async with guard:
        assert guard.allowed is False
        assert "您提问过于频繁" in guard.reject_reason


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

    # 退出后锁被释放
    lock = await fake_redis.get("tg:lock:chat:999")
    assert lock is None


@pytest.mark.asyncio
async def test_rate_limit_and_lock_decorator_rejected(fake_redis):
    """测试 @rate_limit_and_lock 装饰器命中锁互斥时被拦截，目标函数不执行"""
    mock_func = AsyncMock(return_value="executed")
    decorated = rate_limit_and_lock(redis_client=fake_redis)(mock_func)

    # 预设锁已被占用
    await fake_redis.set("tg:lock:chat:999", "other_token")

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
    assert "正在检索思考上一个问题" in msg.reply.call_args[0][0]
