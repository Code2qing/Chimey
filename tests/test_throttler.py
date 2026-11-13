import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.bot.utils.throttler import (
    AgentExecutionGuard,
    _load_rate_limit_context,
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
        # 验证用户 In-flight 互斥锁已占用
        assert f"tg:inflight:{chat_id}:{user_id}" in fake_redis.data
        # 验证用户频次已记录
        user_records = fake_redis.sorted_sets.get(f"tg:ratelimit:{chat_id}:{user_id}", {})
        assert len(user_records) == 1

    # 退出上下文管理器后，permit 与 In-flight 锁已被释放
    permits = fake_redis.sorted_sets.get(SEM_KEY, {})
    assert len(permits) == 0
    assert f"tg:inflight:{chat_id}:{user_id}" not in fake_redis.data


@pytest.mark.asyncio
async def test_agent_execution_guard_inflight_lock(fake_redis):
    """同用户并发提问时，第二个请求被 In-flight 互斥锁拦截，不同用户互不影响"""
    chat_id = 123
    user_id = 456

    guard1 = AgentExecutionGuard(fake_redis, chat_id, user_id)
    guard2 = AgentExecutionGuard(fake_redis, chat_id, user_id)
    guard3 = AgentExecutionGuard(fake_redis, chat_id, 789)

    async with guard1:
        assert guard1.allowed is True

        # 同用户上一条未完成时，第二条被拒绝
        async with guard2:
            assert guard2.allowed is False
            assert "思考中" in guard2.reject_reason

        # 不同用户不受影响
        async with guard3:
            assert guard3.allowed is True

    # guard1 退出后，同用户下一条提问可正常放行
    guard4 = AgentExecutionGuard(fake_redis, chat_id, user_id)
    async with guard4:
        assert guard4.allowed is True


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
    """群级每日积分限额：daily_used < daily_limit 时放行，daily_used >= daily_limit 时被拒"""
    chat_id = 123
    guard1 = AgentExecutionGuard(
        fake_redis, chat_id, 456, daily_limit=100.0, daily_used=95.5
    )
    guard2 = AgentExecutionGuard(
        fake_redis, chat_id, 789, daily_limit=100.0, daily_used=100.0
    )

    async with guard1:
        assert guard1.allowed is True
    async with guard2:
        assert guard2.allowed is False
        assert "今日 Credits 已用尽" in guard2.reject_reason


@pytest.mark.asyncio
async def test_agent_execution_guard_daily_limit_zero_disables(fake_redis):
    """daily_limit=0 表示禁用本群问答：直接拒绝并返回专门的禁用提示文案"""
    guard = AgentExecutionGuard(fake_redis, 123, 456, daily_limit=0)
    async with guard:
        assert guard.allowed is False
        assert "已禁用问答" in guard.reject_reason


@pytest.mark.asyncio
async def test_agent_execution_guard_daily_question_limit(fake_redis):
    """每日问答次数保底：上限内放行并计数，达上限拒绝且被拒不计入（计数器不被拒绝请求顶高）"""
    from src.bot.utils.throttler import _daily_count_key

    chat_id = 123
    key, _ttl = _daily_count_key(chat_id, "Asia/Shanghai")

    guard1 = AgentExecutionGuard(fake_redis, chat_id, 456, daily_question_limit=2)
    async with guard1:
        assert guard1.allowed is True
    guard2 = AgentExecutionGuard(fake_redis, chat_id, 789, daily_question_limit=2)
    async with guard2:
        assert guard2.allowed is True
    assert fake_redis.data[key] == "2"

    guard3 = AgentExecutionGuard(fake_redis, chat_id, 999, daily_question_limit=2)
    async with guard3:
        assert guard3.allowed is False
        assert "今日问答次数已达上限" in guard3.reject_reason
    # 被拒请求经 Lua 回滚，计数仍为 2
    assert fake_redis.data[key] == "2"


@pytest.mark.asyncio
async def test_agent_execution_guard_daily_question_zero_disables(fake_redis):
    """daily_question_limit=0 表示禁用问答（与积分限额同口径）：直接拒绝且不计数"""
    guard = AgentExecutionGuard(fake_redis, 123, 456, daily_question_limit=0)
    async with guard:
        assert guard.allowed is False
        assert "已禁用问答" in guard.reject_reason
    assert not any(k.startswith("tg:dailycount:") for k in fake_redis.data)


@pytest.mark.asyncio
async def test_agent_execution_guard_daily_question_fail_open(fake_redis):
    """次数计数 Redis 异常时 fail-open 放行（保底不拖垮可用性）"""
    orig_eval = fake_redis.eval

    async def flaky_eval(script, numkeys, *args):
        if "tg-daily-count-reserve" in script:
            raise RuntimeError("redis down")
        return await orig_eval(script, numkeys, *args)

    fake_redis.eval = flaky_eval
    guard = AgentExecutionGuard(fake_redis, 123, 456, daily_question_limit=1)
    async with guard:
        assert guard.allowed is True


@pytest.mark.asyncio
async def test_agent_execution_guard_rate_limit_exceeded_and_rejected_not_counted(fake_redis):
    """测试个人频次限流，且被拒的提问不计入滑动窗口（不延长封锁时间）"""
    chat_id = 123
    user_id = 456
    rate_key = f"tg:ratelimit:{chat_id}:{user_id}"

    # 1. 允许 2 次提问
    guard1 = AgentExecutionGuard(fake_redis, chat_id, user_id, rate_limit_count=2, rate_limit_window=60)
    async with guard1:
        assert guard1.allowed is True
    assert await fake_redis.zcard(rate_key) == 1

    guard2 = AgentExecutionGuard(fake_redis, chat_id, user_id, rate_limit_count=2, rate_limit_window=60)
    async with guard2:
        assert guard2.allowed is True
    assert await fake_redis.zcard(rate_key) == 2

    # 2. 第 3 次超频被拒
    guard3 = AgentExecutionGuard(fake_redis, chat_id, user_id, rate_limit_count=2, rate_limit_window=60)
    async with guard3:
        assert guard3.allowed is False
        assert "您提问过于频繁" in guard3.reject_reason

    # 核心断言：被拒后 ZSET 大小依然为 2，未增加！
    assert await fake_redis.zcard(rate_key) == 2

    # 3. 再次尝试依然被拒，且计数仍不增加
    guard4 = AgentExecutionGuard(fake_redis, chat_id, user_id, rate_limit_count=2, rate_limit_window=60)
    async with guard4:
        assert guard4.allowed is False
    assert await fake_redis.zcard(rate_key) == 2


@pytest.mark.asyncio
async def test_agent_execution_guard_rollback_on_semaphore_rejected(fake_redis):
    """群并发占满被拒时，自动回滚已记录的用户频次与 In-flight 锁"""
    chat_id = 123
    user_id = 456
    rate_key = f"tg:ratelimit:{chat_id}:{user_id}"
    inflight_key = f"tg:inflight:{chat_id}:{user_id}"

    # 预占满信号量
    fake_redis.sorted_sets[SEM_KEY] = {"tok1": 9999999999.0, "tok2": 9999999999.0}

    guard = AgentExecutionGuard(fake_redis, chat_id, user_id)
    async with guard:
        assert guard.allowed is False
        assert "已达上限" in guard.reject_reason

    # 用户频次应被回滚为 0，In-flight 锁也被释放
    assert await fake_redis.zcard(rate_key) == 0
    assert inflight_key not in fake_redis.data


@pytest.mark.asyncio
async def test_load_rate_limit_context_defaults():
    """无 session_factory 时回退全局工厂；群无记录 / DB 不可用时 fail-open 回默认值并 daily_used=0.0"""
    res = await _load_rate_limit_context({}, 123)
    assert res == (2, 1000.0, 5, 600, 200, "Asia/Shanghai", 0.0)


@pytest.mark.asyncio
async def test_load_rate_limit_context_no_repo_in_kwargs_uses_default_repo(
    fake_session_factory, monkeypatch
):
    """生产环境 aiogram DI 不注入 chat_repo：仅凭 session_factory 也必须经 default_chat_repo 读到群配置。"""
    import src.bot.utils.throttler as throttler_mod

    chat = MagicMock()
    chat.agent_max_concurrency = 3
    chat.agent_daily_limit = 1
    chat.agent_user_rate_limit_count = 10
    chat.agent_user_rate_limit_window = 120
    chat.agent_daily_question_limit = 50
    chat.timezone = "UTC"
    repo = MagicMock()
    repo.get_chat = AsyncMock(return_value=chat)
    monkeypatch.setattr(throttler_mod, "default_chat_repo", repo)
    llm_repo = MagicMock()
    llm_repo.get_daily_quota_used = AsyncMock(return_value=12.5)

    res = await _load_rate_limit_context(
        {"session_factory": fake_session_factory, "llm_repo": llm_repo}, 123
    )
    assert res == (3, 1, 10, 120, 50, "UTC", 12.5)
    assert fake_session_factory.read_count == 1
    assert fake_session_factory.begin_count == 0
    repo.get_chat.assert_called_once()
    llm_repo.get_daily_quota_used.assert_called_once()


@pytest.mark.asyncio
async def test_load_rate_limit_context_from_db(fake_session_factory):
    """从 DB 读取群配置与今日已用积分"""
    chat = MagicMock()
    chat.agent_max_concurrency = 5
    chat.agent_daily_limit = 100
    chat.agent_user_rate_limit_count = 8
    chat.agent_user_rate_limit_window = 300
    chat.agent_daily_question_limit = 0
    chat.timezone = "Asia/Shanghai"
    repo = MagicMock()
    repo.get_chat = AsyncMock(return_value=chat)
    llm_repo = MagicMock()
    llm_repo.get_daily_quota_used = AsyncMock(return_value=4.25)

    res = await _load_rate_limit_context(
        {"session_factory": fake_session_factory, "chat_repo": repo, "llm_repo": llm_repo}, 123
    )
    assert res == (5, 100, 8, 300, 0, "Asia/Shanghai", 4.25)
    assert fake_session_factory.read_count == 1


@pytest.mark.asyncio
async def test_load_rate_limit_context_db_error_fail_open(fake_session_factory):
    """DB 异常时 fail-open 回退默认值且 daily_used=0.0"""
    repo = MagicMock()
    repo.get_chat = AsyncMock(side_effect=RuntimeError("db down"))

    res = await _load_rate_limit_context(
        {"session_factory": fake_session_factory, "chat_repo": repo}, 123
    )
    assert res == (2, 1000.0, 5, 600, 200, "Asia/Shanghai", 0.0)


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

    # 退出后信号量 permit 与 In-flight 互斥锁均被释放
    permits = fake_redis.sorted_sets.get("tg:sem:chat:999", {})
    assert len(permits) == 0
    assert "tg:inflight:999:888" not in fake_redis.data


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
    """流控实时统计：并发占用与今日已用积分准确"""
    from src.bot.utils.throttler import get_flow_control_stats

    chat_id = -100999
    now = time.time()
    await fake_redis.zadd(f"tg:sem:chat:{chat_id}", {f"{now + 60}:tok1": now + 60})
    await fake_redis.zadd(f"tg:sem:chat:{chat_id}", {f"{now - 10}:tok0": now - 10})

    mock_llm_repo = AsyncMock()
    mock_llm_repo.get_daily_quota_used.return_value = 18.5

    from src.bot.utils.throttler import _daily_count_key
    from tests.conftest import FakeSessionFactory

    count_key, _ttl = _daily_count_key(chat_id, "Asia/Shanghai")
    fake_redis.data[count_key] = "7"

    stats = await get_flow_control_stats(
        fake_redis,
        chat_id,
        session_factory=FakeSessionFactory(),
        timezone_str="Asia/Shanghai",
        llm_repository=mock_llm_repo,
    )
    assert stats == {"sem_in_use": 1, "daily_used": 18.5, "daily_question_count": 7}
