import time
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from src.services.proactive.state import (
    ProactiveStateManager,
    is_in_quiet_hours,
)


def test_is_in_quiet_hours():
    tz = "Asia/Shanghai"

    # 1. 正常时段 01:00 - 08:00
    dt_in = datetime(2026, 9, 23, 3, 30, tzinfo=ZoneInfo(tz))
    assert is_in_quiet_hours("01:00-08:00", tz, dt_in) is True

    dt_out = datetime(2026, 9, 23, 10, 0, tzinfo=ZoneInfo(tz))
    assert is_in_quiet_hours("01:00-08:00", tz, dt_out) is False

    # 2. 跨午夜时段 23:00 - 07:00
    dt_night = datetime(2026, 9, 23, 23, 30, tzinfo=ZoneInfo(tz))
    assert is_in_quiet_hours("23:00-07:00", tz, dt_night) is True

    dt_early = datetime(2026, 9, 23, 6, 15, tzinfo=ZoneInfo(tz))
    assert is_in_quiet_hours("23:00-07:00", tz, dt_early) is True

    dt_day = datetime(2026, 9, 23, 14, 0, tzinfo=ZoneInfo(tz))
    assert is_in_quiet_hours("23:00-07:00", tz, dt_day) is False

    # 3. 非法或空格式防御
    assert is_in_quiet_hours(None, tz) is False
    assert is_in_quiet_hours("invalid", tz) is False


@pytest.mark.asyncio
async def test_proactive_state_manager_cooldown_and_gate():
    redis_mock = AsyncMock()
    state = ProactiveStateManager(redis_mock)

    # 1. 处于惩罚中 -> False
    redis_mock.exists.return_value = 1
    assert await state.check_cooldown_and_gate(100, "utility", 1800) is False

    # 2. 不在惩罚中，但在时间戳 cooldown 中 (距上次仅过去 100s < 1800s) -> False
    redis_mock.exists.return_value = 0
    now_ts = 10000.0
    redis_mock.get.return_value = str(now_ts - 100.0)  # last_intervention
    with patch("time.time", return_value=now_ts):
        assert await state.check_cooldown_and_gate(100, "utility", 1800) is False

    # 3. 不在 cooldown 中 (距上次 2000s > 1800s)，但在被拒退避冷静期 (rejection cooldown) 中 -> False
    redis_mock.exists.side_effect = [0, 1]  # penalty=0, rejection=1
    redis_mock.get.return_value = str(now_ts - 2000.0)
    with patch("time.time", return_value=now_ts):
        assert await state.check_cooldown_and_gate(100, "utility", 1800) is False

    # 4. 消息密度不足 (< 20 条) -> False
    redis_mock.exists.side_effect = [0, 0]  # penalty=0, rejection=0
    redis_mock.get.side_effect = [str(now_ts - 2000.0), "5"]  # last_ts, msg_count=5
    with patch("time.time", return_value=now_ts):
        assert await state.check_cooldown_and_gate(100, "utility", 1800, min_message_gap=20) is False

    # 5. 幽默模式超过当日频次限制 (>= 3) -> False
    redis_mock.exists.side_effect = [0, 0]  # penalty=0, rejection=0
    redis_mock.get.side_effect = [str(now_ts - 8000.0), "20", "3"]  # last_ts, msg_count=20, daily=3
    with patch("time.time", return_value=now_ts):
        assert await state.check_cooldown_and_gate(100, "banter", 7200, min_message_gap=20, max_daily_banter=3) is False

    # 6. 完全达标 -> True
    redis_mock.exists.side_effect = [0, 0]  # penalty=0, rejection=0
    redis_mock.get.side_effect = [str(now_ts - 8000.0), "20", "1"]  # last_ts, msg_count=20, daily=1
    with patch("time.time", return_value=now_ts):
        assert await state.check_cooldown_and_gate(100, "banter", 7200, min_message_gap=20, max_daily_banter=3) is True


@pytest.mark.asyncio
async def test_proactive_state_is_in_cooldown_dynamic_threshold():
    redis_mock = AsyncMock()
    state = ProactiveStateManager(redis_mock)

    now_ts = 5000.0
    # 模拟 1000 秒前有过一次发言
    redis_mock.get.return_value = str(now_ts - 1000.0)

    # 如果冷却阈值设为 7200 秒 -> 还在冷却中，剩余 6200 秒
    in_cool, rem = await state.is_in_cooldown(100, "banter", cooldown_seconds=7200, now_ts=now_ts)
    assert in_cool is True
    assert rem == 6200

    # 管理员在线把冷却阈值调小为 600 秒 -> 动态计算立即生效！已脱离冷却
    in_cool2, rem2 = await state.is_in_cooldown(100, "banter", cooldown_seconds=600, now_ts=now_ts)
    assert in_cool2 is False
    assert rem2 == 0


@pytest.mark.asyncio
async def test_proactive_state_record_incoming_message():
    redis_mock = AsyncMock()
    pipe_mock = MagicMock()
    pipe_mock.execute = AsyncMock(return_value=[0, 0, 0, 16])
    redis_mock.pipeline = MagicMock(return_value=pipe_mock)

    state = ProactiveStateManager(redis_mock)

    # 1. 正常真人发言：调用 pipeline 记录
    res = await state.record_incoming_message(100, 1, 10, is_bot=False)
    assert res == 16
    assert pipe_mock.zadd.called
    assert pipe_mock.incr.called

    # 2. 机器人发言：直接读取计数器返回，绝不执行 pipeline 累加
    redis_mock.get.return_value = "16"
    pipe_mock.reset_mock()
    res_bot = await state.record_incoming_message(100, 2, 999, is_bot=True)
    assert res_bot == 16
    assert not pipe_mock.zadd.called
    assert not pipe_mock.incr.called


@pytest.mark.asyncio
async def test_proactive_state_negative_feedback_window():
    redis_mock = AsyncMock()
    pipe_mock = MagicMock()
    # 模拟 pipeline execute 返回: [rem_count, add_count, zcard=2, expire_bool]
    pipe_mock.execute = AsyncMock(return_value=[0, 1, 2, True])
    redis_mock.pipeline = MagicMock(return_value=pipe_mock)

    state = ProactiveStateManager(redis_mock)

    # 记录负反馈
    count = await state.record_negative_feedback(100, window_seconds=7 * 86400)
    assert count == 2
    assert pipe_mock.zremrangebyscore.called
    assert pipe_mock.zadd.called
    assert pipe_mock.zcard.called

    # 清空负反馈与惩罚
    pipe_mock.reset_mock()
    pipe_mock.execute = AsyncMock(return_value=[1, 1])
    await state.clear_penalty_and_negative_feedbacks(100)
    assert pipe_mock.delete.call_count == 2


@pytest.mark.asyncio
async def test_proactive_state_delayed_tasks():
    redis_mock = AsyncMock()
    pipe_mock = MagicMock()
    pipe_mock.execute = AsyncMock(return_value=[])
    redis_mock.pipeline = MagicMock(return_value=pipe_mock)

    state = ProactiveStateManager(redis_mock)

    # 调度任务
    await state.schedule_delayed_task("task-1", {"chat_id": 123}, 60.0)
    assert pipe_mock.set.called
    assert pipe_mock.zadd.called
    assert pipe_mock.execute.called

    # 消费已到期任务
    redis_mock.eval.return_value = [b"task-1"]
    redis_mock.get.return_value = '{"chat_id": 123}'

    tasks = await state.pop_due_tasks(limit=5)
    assert len(tasks) == 1
    assert tasks[0]["task_id"] == "task-1"
    assert tasks[0]["chat_id"] == 123


@pytest.mark.asyncio
async def test_proactive_state_set_intervention_cooldown():
    redis_mock = AsyncMock()
    pipe_mock = MagicMock()
    pipe_mock.execute = AsyncMock(return_value=[])
    redis_mock.pipeline = MagicMock(return_value=pipe_mock)

    state = ProactiveStateManager(redis_mock)
    now_ts = 1234567.0
    await state.set_intervention_cooldown(
        chat_id=100,
        track="banter",
        cooldown_seconds=1800,
        timezone_str="Asia/Shanghai",
        now_ts=now_ts,
    )

    # 验证设置了时间戳 key
    pipe_mock.set.assert_any_call(
        "tg:proactive:last_intervention:100:banter",
        "1234567.0",
        ex=7 * 86400,
    )
    # 验证重置消息计数器
    pipe_mock.set.assert_any_call("tg:proactive:msg_counter:100", 0)
    assert pipe_mock.incr.called
    assert pipe_mock.execute.called


@pytest.mark.asyncio
async def test_proactive_state_rejection_cooldown():
    redis_mock = AsyncMock()
    state = ProactiveStateManager(redis_mock)

    await state.set_rejection_cooldown(chat_id=123, track="banter", cooldown_seconds=300)
    redis_mock.set.assert_called_once_with(
        "tg:proactive:rejection:123:banter",
        "1",
        ex=300,
    )


@pytest.mark.asyncio
async def test_set_llm_failure_cooldown_writes_rejection_key():
    # 生成失败退避与被拒退避共用同一拦截键：资格检查据此拦截新任务调度
    redis_mock = AsyncMock()
    state = ProactiveStateManager(redis_mock)

    await state.set_llm_failure_cooldown(chat_id=100, track="utility", cooldown_seconds=300)

    redis_mock.set.assert_awaited_once_with("tg:proactive:rejection:100:utility", "1", ex=300)


@pytest.mark.asyncio
async def test_proactive_state_pop_due_tasks_via_fake_redis(fake_redis):
    """S4 回归：pop_due_tasks 经真实 FakeRedis 走 LUA_POP_DUE_TASKS 分支——
    到期任务真实弹出、未到期任务留队、弹出后不重复弹出（旧 FakeRedis.eval
    无此分支时到期任务恒返回 []）。"""
    state = ProactiveStateManager(fake_redis)
    await state.schedule_delayed_task("task-due", {"chat_id": 100}, delay_seconds=5)
    await state.schedule_delayed_task("task-later", {"chat_id": 200}, delay_seconds=3600)

    due = await state.pop_due_tasks(limit=10, now_ts=time.time() + 60)
    assert [t["task_id"] for t in due] == ["task-due"]
    assert due[0]["chat_id"] == 100

    # 已弹出的不再重复弹出；未到期的仍在队列里
    assert await state.pop_due_tasks(limit=10, now_ts=time.time() + 60) == []
    assert await fake_redis.zcard(ProactiveStateManager.DELAYED_QUEUE_KEY) == 1

    rest = await state.pop_due_tasks(limit=10, now_ts=time.time() + 7200)
    assert [t["task_id"] for t in rest] == ["task-later"]
    assert await fake_redis.zcard(ProactiveStateManager.DELAYED_QUEUE_KEY) == 0


@pytest.mark.asyncio
async def test_fake_redis_eval_unknown_script_raises(fake_redis):
    """S4 回归：FakeRedis.eval 遇未识别 Lua 脚本直接抛错（fail-loud），
    不再静默落入二元锁兜底返回错误结果。"""
    with pytest.raises(ValueError, match="未识别的 Lua 脚本"):
        await fake_redis.eval("return redis.call('get', KEYS[1])", 1, "some-key")


@pytest.mark.asyncio
async def test_fake_redis_zrangebyscore(fake_redis):
    """S4：FakeRedis 补 zrangebyscore 真实 ZSET 语义（state.py:119 调用）。"""
    await fake_redis.zadd("k", {"a": 1.0, "b": 5.0, "c": 10.0})
    assert await fake_redis.zrangebyscore("k", min=2, max=9) == ["b"]
    assert await fake_redis.zrangebyscore("k", min="-inf", max="+inf") == ["a", "b", "c"]
    assert await fake_redis.zrangebyscore("k", 0, 5) == ["a", "b"]
    assert await fake_redis.zrangebyscore("k", min=100, max="+inf") == []


@pytest.mark.asyncio
async def test_proactive_state_can_trigger_track_read_only_and_pending_debounce(fake_redis):
    """Stage 0 只读预检不占用 gate_key 锁，且 utility pending 防抖标记能拦截重复触发。"""
    state = ProactiveStateManager(fake_redis)
    chat_id = -100123
    # 满足 min_message_gap
    await fake_redis.set(f"tg:proactive:msg_counter:{chat_id}", "25")

    assert await state.can_trigger_track(chat_id, "utility", cooldown_seconds=1800, min_message_gap=20) is True
    # 只读预检不得提前占锁
    assert await fake_redis.exists(f"tg:proactive:gate:{chat_id}:utility") == 0

    # 登记 utility pending 防抖后，Stage 0 预检返回 False
    await state.mark_utility_pending(chat_id, ttl_seconds=60.0)
    assert await state.can_trigger_track(chat_id, "utility", cooldown_seconds=1800, min_message_gap=20) is False

    # 清除防抖后恢复放行
    await state.clear_utility_pending(chat_id)
    assert await state.can_trigger_track(chat_id, "utility", cooldown_seconds=1800, min_message_gap=20) is True


@pytest.mark.asyncio
async def test_proactive_state_recent_context_ring_buffer(fake_redis):
    state = ProactiveStateManager(fake_redis)
    chat_id = -100456
    for idx in range(5):
        await state.append_recent_context_message(chat_id, f"U{idx}", f"msg {idx}", max_items=3)

    # 按时间从旧到新返回最后 3 条
    ctx = await state.get_recent_context_messages(chat_id, limit=3)
    assert ctx == ["U2: msg 2", "U3: msg 3", "U4: msg 4"]
