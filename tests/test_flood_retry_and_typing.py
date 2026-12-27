"""Telegram 429 退避重试中间件与 typing 引用计数保活单测。"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.methods import GetMe, GetUpdates, SendChatAction, SendMessage

from src.bot.manager import BotManager
from src.bot.request_middlewares import TelegramFloodRetryMiddleware
from src.bot.request_middlewares.flood_retry import _COOLDOWN_PRUNE_THRESHOLD
from src.bot.utils import typing as typing_mod


@pytest.fixture(autouse=True)
def _clean_typing_controllers():
    typing_mod._controllers.clear()
    yield
    typing_mod._controllers.clear()


def _make_fake_bot(bot_id: int = 10001) -> MagicMock:
    bot = MagicMock()
    bot.id = bot_id
    return bot


class _FakeClockAndSleeper:
    """确定性单调时钟与睡眠桩，每次 sleep 推进虚拟时间并记录等待时长。"""

    def __init__(self, start: float = 100.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_flood_retry_retries_send_message_and_succeeds():
    sim = _FakeClockAndSleeper()
    mw = TelegramFloodRetryMiddleware(
        clock=sim.clock,
        sleeper=sim.sleep,
        jitter_fn=lambda _a, _b: 0.2,
    )
    bot = _make_fake_bot(101)
    method = SendMessage(chat_id=-1002196733493, text="hello")
    err = TelegramRetryAfter(method=method, message="Too Many Requests: retry after 8", retry_after=8)

    make_request = AsyncMock(side_effect=[err, "ok_msg"])
    result = await mw(make_request, bot, method)

    assert result == "ok_msg"
    assert make_request.await_count == 2
    assert sim.sleeps == [pytest.approx(8.7)]


@pytest.mark.asyncio
async def test_flood_retry_handles_zero_negative_retry_after_no_chat_id_and_passthrough():
    sim = _FakeClockAndSleeper()
    mw = TelegramFloodRetryMiddleware(
        clock=sim.clock,
        sleeper=sim.sleep,
        jitter_fn=lambda _a, _b: 0.0,
    )
    bot = _make_fake_bot(101)

    # 无 chat_id 方法 (GetMe) + retry_after <= 0 仍按 safety_buffer 退避并重试
    get_me = GetMe()
    err_zero = TelegramRetryAfter(method=get_me, message="retry after 0", retry_after=0)
    err_neg = TelegramRetryAfter(method=get_me, message="retry after -3", retry_after=-3)
    res = await mw(AsyncMock(side_effect=[err_zero, err_neg, "me_ok"]), bot, get_me)
    assert res == "me_ok"
    assert sim.sleeps == [pytest.approx(0.5), pytest.approx(0.5)]

    # 非 429 异常直接透传不重试
    msg = SendMessage(chat_id=-1001, text="bad")
    bad_req = TelegramBadRequest(method=msg, message="Bad Request: chat not found")
    make_bad = AsyncMock(side_effect=bad_req)
    with pytest.raises(TelegramBadRequest):
        await mw(make_bad, bot, msg)
    assert make_bad.await_count == 1


@pytest.mark.asyncio
async def test_flood_retry_skips_get_updates_and_send_chat_action():
    sim = _FakeClockAndSleeper()
    mw = TelegramFloodRetryMiddleware(clock=sim.clock, sleeper=sim.sleep, jitter_fn=lambda _a, _b: 0.0)
    bot = _make_fake_bot(101)

    mw._record_cooldown((101, "-1001"), 10.0)

    action_method = SendChatAction(chat_id=-1001, action="typing")
    action_err = TelegramRetryAfter(method=action_method, message="retry after 3", retry_after=3)
    with pytest.raises(TelegramRetryAfter):
        await mw(AsyncMock(side_effect=action_err), bot, action_method)

    updates_method = GetUpdates()
    updates_err = TelegramRetryAfter(method=updates_method, message="retry after 3", retry_after=3)
    with pytest.raises(TelegramRetryAfter):
        await mw(AsyncMock(side_effect=updates_err), bot, updates_method)

    assert sim.sleeps == []


@pytest.mark.asyncio
async def test_flood_retry_abort_limits_and_active_cooldown_fast_fail():
    """验证最大重试次数、单次退避上限（含活跃超限冷却快返）以及累计等待预算上限。"""
    bot = _make_fake_bot(101)
    method = SendMessage(chat_id=-1001, text="hello")
    e1 = TelegramRetryAfter(method=method, message="retry after 1", retry_after=1)
    e20 = TelegramRetryAfter(method=method, message="retry after 20", retry_after=20)
    e10 = TelegramRetryAfter(method=method, message="retry after 10", retry_after=10)
    e31 = TelegramRetryAfter(method=method, message="retry after 31", retry_after=31)

    cases = [
        ("max_retries", {"max_retries": 3}, [e1, e1, e1, e1], 4, [pytest.approx(1.5)] * 3),
        ("single_cap", {"max_retry_after": 30.0}, [e31], 1, []),
        (
            "total_budget",
            {"max_retries": 3, "max_retry_after": 30.0, "max_total_wait": 45.0, "safety_buffer": 0.5},
            [e20, e20, e10],
            3,
            [pytest.approx(20.5), pytest.approx(20.5)],
        ),
    ]
    for label, kw, side_effect, exp_calls, exp_sleeps in cases:
        sim = _FakeClockAndSleeper()
        mw = TelegramFloodRetryMiddleware(clock=sim.clock, sleeper=sim.sleep, jitter_fn=lambda _a, _b: 0.0, **kw)
        make_request = AsyncMock(side_effect=side_effect)
        with pytest.raises(TelegramRetryAfter):
            await mw(make_request, bot, method)
        assert make_request.await_count == exp_calls, label
        assert sim.sleeps == exp_sleeps, label

        if label == "single_cap":
            # 紧接着同群请求命中活跃超限冷却窗口，应直接快速失败而不发网络请求
            make_request2 = AsyncMock(return_value="should_not_send")
            with pytest.raises(TelegramRetryAfter) as exc_info:
                await mw(make_request2, bot, method)
            assert make_request2.await_count == 0
            assert exc_info.value.retry_after >= 31


@pytest.mark.asyncio
async def test_flood_retry_cooldown_is_scoped_by_bot_id_and_chat_id_and_prunes():
    sim = _FakeClockAndSleeper()
    mw = TelegramFloodRetryMiddleware(
        clock=sim.clock,
        sleeper=sim.sleep,
        jitter_fn=lambda _a, _b: 0.1,
    )
    bot1 = _make_fake_bot(101)
    bot2 = _make_fake_bot(202)
    m_group1 = SendMessage(chat_id=-1001, text="g1")
    m_group2 = SendMessage(chat_id=-1002, text="g2")

    mw._record_cooldown((101, "-1001"), 8.5)

    assert await mw(AsyncMock(return_value="ok_g2"), bot1, m_group2) == "ok_g2"
    assert await mw(AsyncMock(return_value="ok_b2"), bot2, m_group1) == "ok_b2"
    assert sim.sleeps == []

    assert await mw(AsyncMock(return_value="ok_g1"), bot1, m_group1) == "ok_g1"
    assert sim.sleeps == [pytest.approx(8.6)]

    for i in range(_COOLDOWN_PRUNE_THRESHOLD + 5):
        mw._cooldown_until[(101, f"-200{i}")] = sim.now - 1.0
    mw._record_cooldown((101, "-9999"), 5.0)
    assert list(mw._cooldown_until.keys()) == [(101, "-9999")]


@pytest.mark.asyncio
async def test_flood_retry_concurrent_wait_and_cancellation_propagation():
    now = 100.0
    gate = asyncio.Event()
    started_sleep = asyncio.Event()

    async def _blocking_sleep(seconds: float) -> None:
        nonlocal now
        started_sleep.set()
        await gate.wait()
        now += seconds

    mw = TelegramFloodRetryMiddleware(
        clock=lambda: now,
        sleeper=_blocking_sleep,
        jitter_fn=lambda _a, _b: 0.0,
    )
    bot = _make_fake_bot(101)
    m1 = SendMessage(chat_id=-1001, text="first")
    m2 = SendMessage(chat_id=-1001, text="second")
    err = TelegramRetryAfter(method=m1, message="retry after 5", retry_after=5)

    req1 = AsyncMock(side_effect=[err, "ok1"])
    req2 = AsyncMock(return_value="ok2")

    t1 = asyncio.create_task(mw(req1, bot, m1))
    await asyncio.wait_for(started_sleep.wait(), timeout=1.0)
    t2 = asyncio.create_task(mw(req2, bot, m2))
    await asyncio.sleep(0)
    assert req2.await_count == 0

    t2.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t2
    assert (101, "-1001") in mw._cooldown_until

    gate.set()
    assert await t1 == "ok1"
    assert req1.await_count == 2


@pytest.mark.asyncio
async def test_bot_manager_create_bot_mounts_flood_retry_middleware_end_to_end():
    bot = BotManager.create_bot("555:AAECAwQFBgcICQoLDA0ODw")
    try:
        flood_mws = [m for m in list(bot.session.middleware) if isinstance(m, TelegramFloodRetryMiddleware)]
        assert len(flood_mws) == 1

        sim = _FakeClockAndSleeper()
        flood_mws[0]._clock = sim.clock
        flood_mws[0]._sleeper = sim.sleep
        flood_mws[0]._jitter_fn = lambda _a, _b: 0.0

        fake_msg = MagicMock(message_id=999)
        method_err = TelegramRetryAfter(
            method=SendMessage(chat_id=-1001, text="hi"),
            message="Too Many Requests: retry after 4",
            retry_after=4,
        )
        with patch.object(
            bot.session,
            "make_request",
            new=AsyncMock(side_effect=[method_err, fake_msg]),
        ) as mock_make_req:
            sent = await bot.send_message(chat_id=-1001, text="hi")

        assert sent is fake_msg
        assert mock_make_req.await_count == 2
        assert sim.sleeps == [pytest.approx(4.5)]
    finally:
        await bot.session.close()


@pytest.mark.asyncio
async def test_typing_deduplicates_concurrent_holders_and_prioritizes_record_voice(monkeypatch):
    monkeypatch.setattr(typing_mod, "CHAT_ACTION_INTERVAL_SECONDS", 10.0)

    sent_actions: list[tuple[int, str]] = []
    first_sent = asyncio.Event()
    upgraded_sent = asyncio.Event()
    reverted_sent = asyncio.Event()

    async def _fake_send_chat_action(chat_id: int, action: str) -> bool:
        sent_actions.append((chat_id, action))
        if len(sent_actions) == 1:
            first_sent.set()
        elif action == "record_voice":
            upgraded_sent.set()
        elif len(sent_actions) >= 3 and action == "typing":
            reverted_sent.set()
        return True

    bot = MagicMock()
    bot.id = 777
    bot.send_chat_action = AsyncMock(side_effect=_fake_send_chat_action)

    t1 = asyncio.create_task(typing_mod.keep_typing_alive(bot, -1001))
    await asyncio.wait_for(first_sent.wait(), timeout=1.0)

    t2 = asyncio.create_task(typing_mod.keep_typing_alive(bot, -1001))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert sent_actions == [(-1001, "typing")]

    t_voice = asyncio.create_task(typing_mod.keep_chat_action_alive(bot, -1001, action="record_voice"))
    await asyncio.wait_for(upgraded_sent.wait(), timeout=1.0)
    assert sent_actions[-1] == (-1001, "record_voice")

    t_upload = asyncio.create_task(typing_mod.keep_chat_action_alive(bot, -1001, action="upload_voice"))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert sent_actions[-1] == (-1001, "record_voice")
    await typing_mod.stop_typing_task(t_upload)

    await typing_mod.stop_typing_task(t_voice)
    await asyncio.wait_for(reverted_sent.wait(), timeout=1.0)
    assert sent_actions[-1] == (-1001, "typing")

    await typing_mod.stop_typing_task(t1)
    assert (777, "-1001") in typing_mod._controllers
    await typing_mod.stop_typing_task(t2)
    assert (777, "-1001") not in typing_mod._controllers


@pytest.mark.asyncio
async def test_typing_backoff_cancel_and_stop_on_retry_after(monkeypatch):
    monkeypatch.setattr(typing_mod, "CHAT_ACTION_INTERVAL_SECONDS", 10.0)
    monkeypatch.setattr(typing_mod, "CHAT_ACTION_MAX_RETRY_AFTER", 30.0)

    real_sleep = asyncio.sleep
    sleeps: list[float] = []
    resumed = asyncio.Event()
    calls = 0

    async def _fake_sleep(sec: float) -> None:
        sleeps.append(sec)
        await real_sleep(0)

    async def _fake_send_chat_action(chat_id: int, action: str) -> bool:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise TelegramRetryAfter(
                method=SendChatAction(chat_id=chat_id, action=action),
                message="Too Many Requests: retry after 2",
                retry_after=2,
            )
        resumed.set()
        return True

    bot = MagicMock(id=888, send_chat_action=AsyncMock(side_effect=_fake_send_chat_action))
    with patch("src.bot.utils.typing.asyncio.sleep", side_effect=_fake_sleep):
        task = asyncio.create_task(typing_mod.keep_typing_alive(bot, -1002))
        await asyncio.wait_for(resumed.wait(), timeout=1.0)
        await typing_mod.stop_typing_task(task)

    assert sleeps == [pytest.approx(2.5)]
    assert calls == 2
    assert (888, "-1002") not in typing_mod._controllers

    # 超过 CHAT_ACTION_MAX_RETRY_AFTER 时优雅唤醒全部持有者退出
    bot2 = MagicMock(
        id=889,
        send_chat_action=AsyncMock(
            side_effect=TelegramRetryAfter(
                method=SendChatAction(chat_id=-1002, action="typing"),
                message="Too Many Requests: retry after 60",
                retry_after=60,
            )
        ),
    )
    t_a = asyncio.create_task(typing_mod.keep_typing_alive(bot2, -1002))
    t_b = asyncio.create_task(typing_mod.keep_typing_alive(bot2, -1002))
    await asyncio.wait_for(asyncio.gather(t_a, t_b), timeout=1.0)
    assert (889, "-1002") not in typing_mod._controllers

    # 429 退避睡眠期间被取消应立即退出并清理控制器
    in_backoff = asyncio.Event()

    async def _hang_sleep(_sec: float) -> None:
        in_backoff.set()
        await asyncio.Event().wait()

    bot3 = MagicMock(
        id=890,
        send_chat_action=AsyncMock(
            side_effect=TelegramRetryAfter(
                method=SendChatAction(chat_id=-1003, action="typing"),
                message="Too Many Requests: retry after 10",
                retry_after=10,
            )
        ),
    )
    with patch("src.bot.utils.typing.asyncio.sleep", side_effect=_hang_sleep):
        t_cancel = asyncio.create_task(typing_mod.keep_typing_alive(bot3, -1003))
        await asyncio.wait_for(in_backoff.wait(), timeout=1.0)
        await asyncio.wait_for(typing_mod.stop_typing_task(t_cancel), timeout=1.0)

    assert (890, "-1003") not in typing_mod._controllers
