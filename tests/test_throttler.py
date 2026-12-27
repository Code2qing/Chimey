import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.bot.utils.throttler import (
    AgentExecutionGuard,
    _daily_count_key,
    _load_rate_limit_context,
    get_flow_control_stats,
    rate_limit_and_lock,
)
from tests.conftest import FakeSessionFactory

SEM_KEY = "tg:sem:chat:123"


@pytest.mark.asyncio
async def test_agent_execution_guard_normal_and_inflight_lock(fake_redis):
    """验证 permit / In-flight 锁占用与退出释放，以及同用户并发拦截、不同用户隔离。"""
    chat_id, user_id = 123, 456
    guard1 = AgentExecutionGuard(fake_redis, chat_id, user_id)

    async with guard1:
        assert guard1.allowed is True
        assert guard1.reject_reason is None
        assert len(fake_redis.sorted_sets.get(SEM_KEY, {})) == 1
        assert f"tg:inflight:{chat_id}:{user_id}" in fake_redis.data
        assert len(fake_redis.sorted_sets.get(f"tg:ratelimit:{chat_id}:{user_id}", {})) == 1

        # 同用户并发被拒，不同用户放行
        async with AgentExecutionGuard(fake_redis, chat_id, user_id) as guard_dup:
            assert guard_dup.allowed is False
            assert "思考中" in guard_dup.reject_reason
        async with AgentExecutionGuard(fake_redis, chat_id, 789) as guard_other:
            assert guard_other.allowed is True

    assert len(fake_redis.sorted_sets.get(SEM_KEY, {})) == 0
    assert f"tg:inflight:{chat_id}:{user_id}" not in fake_redis.data

    async with AgentExecutionGuard(fake_redis, chat_id, user_id) as guard_after:
        assert guard_after.allowed is True


@pytest.mark.asyncio
async def test_agent_execution_guard_semaphore_limits(fake_redis):
    """验证默认并发 2 与自定义并发 1，及退出释放后可复用。"""
    chat_id = 123
    guards = [AgentExecutionGuard(fake_redis, chat_id, 456 + i) for i in range(3)]
    async with guards[0]:
        assert guards[0].allowed is True
        async with guards[1]:
            assert guards[1].allowed is True
            async with guards[2]:
                assert guards[2].allowed is False
                assert "已达上限" in guards[2].reject_reason

    async with AgentExecutionGuard(fake_redis, chat_id, 456, max_concurrency=1) as g1:
        assert g1.allowed is True
        async with AgentExecutionGuard(fake_redis, chat_id, 789, max_concurrency=1) as g2:
            assert g2.allowed is False
            assert "已达上限" in g2.reject_reason

    async with AgentExecutionGuard(fake_redis, chat_id, 789, max_concurrency=1) as g3:
        assert g3.allowed is True


@pytest.mark.asyncio
async def test_agent_execution_guard_daily_credits_limit(fake_redis):
    """群级每日积分限额：未超限放行、达上限拒绝、daily_limit=0 禁用问答。"""
    async with AgentExecutionGuard(fake_redis, 123, 456, daily_limit=100.0, daily_used=95.5) as g_ok:
        assert g_ok.allowed is True

    async with AgentExecutionGuard(fake_redis, 123, 789, daily_limit=100.0, daily_used=100.0) as g_full:
        assert g_full.allowed is False
        assert "今日 Credits 已用尽" in g_full.reject_reason

    async with AgentExecutionGuard(fake_redis, 123, 456, daily_limit=0) as g_zero:
        assert g_zero.allowed is False
        assert "已禁用问答" in g_zero.reject_reason


@pytest.mark.asyncio
async def test_agent_execution_guard_daily_question_limit(fake_redis):
    """每日问答次数上限：正常计数与拒后回滚、0 禁用不计数、Redis 故障 fail-open。"""
    chat_id = 123
    key, _ttl = _daily_count_key(chat_id, "Asia/Shanghai")

    async with AgentExecutionGuard(fake_redis, chat_id, 456, daily_question_limit=0) as g_zero:
        assert g_zero.allowed is False
        assert "已禁用问答" in g_zero.reject_reason
    assert not any(k.startswith("tg:dailycount:") for k in fake_redis.data)

    for uid in (456, 789):
        async with AgentExecutionGuard(fake_redis, chat_id, uid, daily_question_limit=2) as g:
            assert g.allowed is True
    assert fake_redis.data[key] == "2"

    async with AgentExecutionGuard(fake_redis, chat_id, 999, daily_question_limit=2) as g_over:
        assert g_over.allowed is False
        assert "今日问答次数已达上限" in g_over.reject_reason
    assert fake_redis.data[key] == "2"

    orig_eval = fake_redis.eval

    async def flaky_eval(script, numkeys, *args):
        if "tg-daily-count-reserve" in script:
            raise RuntimeError("redis down")
        return await orig_eval(script, numkeys, *args)

    fake_redis.eval = flaky_eval
    async with AgentExecutionGuard(fake_redis, chat_id, 999, daily_question_limit=1) as g_fail_open:
        assert g_fail_open.allowed is True


@pytest.mark.asyncio
async def test_agent_execution_guard_rate_limit_exceeded_and_rejected_not_counted(fake_redis):
    """个人频次限流，且被拒提问不计入滑动窗口（不延长封锁时间）。"""
    chat_id, user_id = 123, 456
    rate_key = f"tg:ratelimit:{chat_id}:{user_id}"

    for expected_count in (1, 2):
        async with AgentExecutionGuard(fake_redis, chat_id, user_id, rate_limit_count=2, rate_limit_window=60) as g:
            assert g.allowed is True
        assert await fake_redis.zcard(rate_key) == expected_count

    for _ in range(2):
        async with AgentExecutionGuard(fake_redis, chat_id, user_id, rate_limit_count=2, rate_limit_window=60) as g:
            assert g.allowed is False
            assert "您提问过于频繁" in g.reject_reason
        assert await fake_redis.zcard(rate_key) == 2


@pytest.mark.asyncio
async def test_agent_execution_guard_rollback_on_semaphore_rejected(fake_redis):
    """群并发占满被拒时，自动回滚已记录的用户频次与 In-flight 锁。"""
    chat_id, user_id = 123, 456
    rate_key = f"tg:ratelimit:{chat_id}:{user_id}"
    inflight_key = f"tg:inflight:{chat_id}:{user_id}"
    fake_redis.sorted_sets[SEM_KEY] = {"tok1": 9999999999.0, "tok2": 9999999999.0}

    async with AgentExecutionGuard(fake_redis, chat_id, user_id) as guard:
        assert guard.allowed is False
        assert "已达上限" in guard.reject_reason

    assert await fake_redis.zcard(rate_key) == 0
    assert inflight_key not in fake_redis.data


@pytest.mark.asyncio
async def test_load_rate_limit_context_sources_and_fail_open(monkeypatch):
    """验证流控配置加载：空上下文默认值、默认 repo DI、显式 repo 读取及 DB 故障 fail-open。"""
    import src.bot.utils.throttler as throttler_mod

    default_tuple = (2, 1000.0, 5, 600, 200, "Asia/Shanghai", 0.0)
    assert await _load_rate_limit_context({}, 123) == default_tuple

    # 无 chat_repo DI 时必须经 default_chat_repo 读到群配置
    chat = MagicMock(
        agent_max_concurrency=3,
        agent_daily_limit=1,
        agent_user_rate_limit_count=10,
        agent_user_rate_limit_window=120,
        agent_daily_question_limit=50,
        timezone="UTC",
    )
    default_repo = MagicMock(get_chat=AsyncMock(return_value=chat))
    monkeypatch.setattr(throttler_mod, "default_chat_repo", default_repo)
    llm_repo = MagicMock(get_daily_quota_used=AsyncMock(return_value=12.5))
    sf1 = FakeSessionFactory()
    assert await _load_rate_limit_context({"session_factory": sf1, "llm_repo": llm_repo}, 123) == (
        3, 1, 10, 120, 50, "UTC", 12.5
    )
    assert sf1.read_count == 1 and sf1.begin_count == 0

    # 显式传入 chat_repo 读取群配置（含 0 禁用）
    chat2 = MagicMock(
        agent_max_concurrency=5,
        agent_daily_limit=100,
        agent_user_rate_limit_count=8,
        agent_user_rate_limit_window=300,
        agent_daily_question_limit=0,
        timezone="Asia/Shanghai",
    )
    explicit_repo = MagicMock(get_chat=AsyncMock(return_value=chat2))
    llm_repo2 = MagicMock(get_daily_quota_used=AsyncMock(return_value=4.25))
    sf2 = FakeSessionFactory()
    assert await _load_rate_limit_context(
        {"session_factory": sf2, "chat_repo": explicit_repo, "llm_repo": llm_repo2}, 123
    ) == (5, 100, 8, 300, 0, "Asia/Shanghai", 4.25)

    # DB 异常 fail-open 回默认
    err_repo = MagicMock(get_chat=AsyncMock(side_effect=RuntimeError("db down")))
    assert await _load_rate_limit_context({"session_factory": FakeSessionFactory(), "chat_repo": err_repo}, 123) == default_tuple


@pytest.mark.asyncio
async def test_rate_limit_and_lock_decorator_allow_and_reject(fake_redis):
    """验证 @rate_limit_and_lock 正常放行释放以及信号量占满时拦截并回复提示。"""
    mock_func = AsyncMock(return_value="executed")
    decorated = rate_limit_and_lock(redis_client=fake_redis)(mock_func)

    msg = MagicMock()
    msg.chat.id = 999
    msg.from_user.id = 888
    msg.reply = AsyncMock()

    assert await decorated(msg) == "executed"
    mock_func.assert_called_once_with(msg)
    assert len(fake_redis.sorted_sets.get("tg:sem:chat:999", {})) == 0
    assert "tg:inflight:999:888" not in fake_redis.data

    mock_func.reset_mock()
    fake_redis.sorted_sets["tg:sem:chat:999"] = {"tok1": 9999999999.0, "tok2": 9999999999.0}
    assert await decorated(msg) is None
    mock_func.assert_not_called()
    msg.reply.assert_called_once()
    assert "已达上限" in msg.reply.call_args[0][0]


@pytest.mark.asyncio
async def test_get_flow_control_stats(fake_redis):
    """流控实时统计：并发占用（过滤过期 permit）、今日已用积分与问答次数准确。"""
    chat_id = -100999
    now = time.time()
    await fake_redis.zadd(f"tg:sem:chat:{chat_id}", {f"{now + 60}:tok1": now + 60})
    await fake_redis.zadd(f"tg:sem:chat:{chat_id}", {f"{now - 10}:tok0": now - 10})

    mock_llm_repo = AsyncMock()
    mock_llm_repo.get_daily_quota_used.return_value = 18.5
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
