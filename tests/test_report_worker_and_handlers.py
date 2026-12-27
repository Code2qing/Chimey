"""零点定时 ReportWorker、群聊 /report 命令与超管单群报告配置面板测试。"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.exceptions import TelegramForbiddenError

from src.bot.handlers.admin.chat_menu_keyboards import _build_chat_menu_keyboard
from src.bot.handlers.admin.reports import (
    cb_admin_report_menu,
    cb_admin_report_min_prompt,
    cb_admin_report_preview,
    cb_admin_report_toggle,
    handle_admin_report_min_input,
)
from src.bot.handlers.report import ReportCommandFilter, cmd_group_report, parse_report_type_arg
from src.bot.states import AdminReportInputState
from src.db.report_models import ChatReportConfig
from src.services.report.constants import (
    REPORT_DELIVERY_LOCK_PERSIST_TTL_SECONDS,
    REPORT_TYPE_DAILY,
    REPORT_TYPE_MONTHLY,
    REPORT_TYPE_WEEKLY,
)
from src.services.report.period import resolve_report_period
from src.services.report.types import (
    GroupReportData,
    RenderedReportCard,
    ReportHighlights,
    SpeakerStat,
)
from src.workers.report_worker import ReportWorker
from tests.conftest import FakeRedis, FakeSessionFactory


@pytest.fixture(autouse=True)
def _stub_report_card_render(monkeypatch):
    """Worker 与命令测试聚焦调度/去重/权限，跳过真实 Pillow 绘图以提速（渲染测试由 test_report_core.py 覆盖）。"""
    monkeypatch.setattr(
        "src.services.report.delivery.render_report_card",
        lambda data, chat_username=None: RenderedReportCard(
            png_bytes=b"\x89PNG\r\n\x1a\nstub",
            filename=f"chimey_{data.period.report_type}_{data.period.period_key}.png",
            caption_html="<b>stub</b>",
            fallback_html="<b>stub fallback</b>",
        ),
    )


def _make_sample_report(
    chat_id: int = -1001,
    total_messages: int = 42,
    report_type: str = REPORT_TYPE_DAILY,
) -> GroupReportData:
    period = resolve_report_period(
        report_type, "Asia/Shanghai", now_utc=datetime(2026, 12, 27, 0, 5, tzinfo=UTC)
    )
    return GroupReportData(
        chat_id=chat_id,
        chat_title="测试群",
        timezone_str="Asia/Shanghai",
        locale="zh-CN",
        period=period,
        total_messages=total_messages,
        prev_total_messages=30,
        delta_pct=40.0 if total_messages else -100.0,
        active_users=5 if total_messages else 0,
        reply_count=10 if total_messages else 0,
        reply_rate_pct=23.8 if total_messages else 0.0,
        media_total=4 if total_messages else 0,
        photo_count=4 if total_messages else 0,
        sticker_count=0,
        voice_count=0,
        video_count=0,
        document_count=0,
        activity_buckets=(0,) * 20 + (total_messages, 0, 0, 0),
        peak_bucket_index=20,
        peak_count=total_messages,
        active_buckets=1 if total_messages else 0,
        top_speakers=(SpeakerStat(1, "张三", total_messages, 100.0),) if total_messages else (),
        hot_words=(),
        highlights=ReportHighlights(),
    )


def _make_mock_aggregator(report_data: GroupReportData) -> AsyncMock:
    agg = AsyncMock()
    agg.fetch_raw_snapshot_in_session.return_value = SimpleNamespace(marker="raw")
    agg.finalize_snapshot_async.return_value = report_data
    agg.build_report.return_value = report_data
    return agg


def _make_fsm() -> MagicMock:
    store: dict[str, object] = {}
    state_box: dict[str, object] = {"state": None}
    fsm = MagicMock()
    fsm.clear = AsyncMock(side_effect=lambda: (store.clear(), state_box.update(state=None)))
    fsm.set_state = AsyncMock(side_effect=lambda s: state_box.update(state=s))
    fsm.get_state = AsyncMock(side_effect=lambda: state_box["state"])
    fsm.update_data = AsyncMock(side_effect=lambda **kw: store.update(kw))
    fsm.get_data = AsyncMock(side_effect=lambda: dict(store))
    return fsm


def _make_callback(data: str, *, bot: AsyncMock | None = None) -> MagicMock:
    cb = MagicMock()
    cb.data = data
    cb.from_user = MagicMock(id=999, language_code="zh-CN")
    cb.message = MagicMock()
    cb.message.edit_text = AsyncMock()
    cb.message.chat = MagicMock(id=999)
    cb.answer = AsyncMock()
    cb.bot = bot or AsyncMock()
    return cb


@pytest.mark.asyncio
async def test_report_worker_delivers_at_midnight_and_dedupes():
    bot = AsyncMock()
    bot.get_chat.return_value = SimpleNamespace(username="test_group")
    bot.send_photo = AsyncMock()

    chat = SimpleNamespace(
        chat_id=-1001, title="测试群", timezone="Asia/Shanghai", language="zh-CN", bot_id=None, is_active=True
    )
    cfg = ChatReportConfig(
        chat_id=-1001, daily_enabled=True, weekly_enabled=False, monthly_enabled=False, min_messages=10
    )

    c_repo = AsyncMock()
    c_repo.get_chat.return_value = chat
    r_repo = AsyncMock()
    r_repo.list_enabled_chats.return_value = [(chat, cfg)]
    r_repo.get_config.return_value = cfg
    r_repo.mark_period_delivered = AsyncMock()

    agg = _make_mock_aggregator(_make_sample_report(-1001, total_messages=42))
    redis_fake = FakeRedis()
    worker = ReportWorker(
        bot=bot,
        session_factory=FakeSessionFactory(AsyncMock()),
        redis_client=redis_fake,
        r_repo=r_repo,
        c_repo=c_repo,
        aggregator=agg,
    )
    # 2026-12-26 16:05 UTC == 2026-12-27 00:05 Asia/Shanghai
    midnight_utc = datetime(2026, 12, 26, 16, 5, tzinfo=UTC)
    sent = await worker.run_once(now_utc=midnight_utc)
    assert sent == 1
    bot.send_photo.assert_awaited_once()
    assert bot.send_photo.await_args.kwargs["disable_notification"] is True
    sent_kb = bot.send_photo.await_args.kwargs["reply_markup"]
    assert [b.callback_data for b in sent_kb.inline_keyboard[0]] == [
        "rpt:gen:daily", "rpt:gen:weekly", "rpt:gen:monthly"
    ]
    r_repo.mark_period_delivered.assert_awaited_once()

    # 同一窗口再次轮询被 Redis 锁拦截，绝不重复发送
    sent_again = await worker.run_once(now_utc=midnight_utc)
    assert sent_again == 0
    assert bot.send_photo.await_count == 1


@pytest.mark.asyncio
async def test_report_worker_multibot_unbound_skips_safely_without_aborting_other_chats():
    """P0 回归：多 Bot 下存在 bot_id=None 群组时跳过不崩，且不影响同轮后续已绑定群组投递。"""
    bot_a = AsyncMock()
    bot_a.get_chat.return_value = SimpleNamespace(username="bound_group")
    bot_a.send_photo = AsyncMock()
    bot_b = AsyncMock()

    bm = MagicMock()
    bm.get_all_bots.return_value = [bot_a, bot_b]
    bm.get_bot.side_effect = lambda bid: bot_a if bid == 101 else (bot_b if bid == 102 else None)

    chat_unbound = SimpleNamespace(chat_id=-1001, title="未绑定群", timezone="UTC", language="zh-CN", bot_id=None, is_active=True)
    chat_bound = SimpleNamespace(chat_id=-1002, title="已绑定群", timezone="UTC", language="zh-CN", bot_id=101, is_active=True)
    cfg1 = ChatReportConfig(chat_id=-1001, daily_enabled=True, min_messages=5)
    cfg2 = ChatReportConfig(chat_id=-1002, daily_enabled=True, min_messages=5)

    c_repo = AsyncMock()
    c_repo.get_chat.side_effect = lambda _s, cid: chat_bound if cid == -1002 else chat_unbound
    r_repo = AsyncMock()
    r_repo.list_enabled_chats.return_value = [(chat_unbound, cfg1), (chat_bound, cfg2)]
    r_repo.get_config.side_effect = lambda _s, cid: cfg2 if cid == -1002 else cfg1
    r_repo.mark_period_delivered = AsyncMock()

    worker = ReportWorker(
        bot_manager=bm,
        session_factory=FakeSessionFactory(AsyncMock()),
        redis_client=FakeRedis(),
        r_repo=r_repo,
        c_repo=c_repo,
        aggregator=_make_mock_aggregator(_make_sample_report(-1002, total_messages=25)),
    )
    sent = await worker.run_once(now_utc=datetime(2026, 12, 27, 0, 5, tzinfo=UTC))
    assert sent == 1
    bot_a.send_photo.assert_awaited_once()
    bot_b.send_photo.assert_not_awaited()


@pytest.mark.asyncio
async def test_report_worker_keeps_extended_lock_if_cursor_persist_fails_after_send():
    """P1 回归：发图成功但落库游标异常时必须保留并延长 Redis 锁，绝不重发刷屏。"""
    bot = AsyncMock()
    bot.get_chat.return_value = SimpleNamespace(username=None)
    bot.send_photo = AsyncMock()

    chat = SimpleNamespace(chat_id=-1008, title="测试群", timezone="UTC", language="zh-CN", bot_id=None, is_active=True)
    cfg = ChatReportConfig(chat_id=-1008, daily_enabled=True, min_messages=5)
    c_repo = AsyncMock()
    c_repo.get_chat.return_value = chat
    r_repo = AsyncMock()
    r_repo.list_enabled_chats.return_value = [(chat, cfg)]
    r_repo.get_config.return_value = cfg
    r_repo.mark_period_delivered = AsyncMock(side_effect=RuntimeError("db write timeout"))

    redis_fake = FakeRedis()
    worker = ReportWorker(
        bot=bot,
        session_factory=FakeSessionFactory(AsyncMock()),
        redis_client=redis_fake,
        r_repo=r_repo,
        c_repo=c_repo,
        aggregator=_make_mock_aggregator(_make_sample_report(-1008, total_messages=20)),
    )
    t_utc = datetime(2026, 12, 27, 0, 10, tzinfo=UTC)
    assert await worker.run_once(now_utc=t_utc) == 1
    assert bot.send_photo.await_count == 1
    lock_key = "tg:report:lock:-1008:daily:2026-12-26"
    assert lock_key in redis_fake.data
    assert redis_fake.ttls[lock_key] == REPORT_DELIVERY_LOCK_PERSIST_TTL_SECONDS

    # 下一轮巡检命中锁，绝不二次发图
    assert await worker.run_once(now_utc=t_utc) == 0
    assert bot.send_photo.await_count == 1


@pytest.mark.asyncio
async def test_report_worker_fails_closed_when_redis_lock_unavailable():
    """Codex P2 回归：Redis 异常无法抢占分布式锁时必须 Fail-Closed 暂缓发送，恢复后再正常送达。"""
    bot = AsyncMock()
    bot.get_chat.return_value = SimpleNamespace(username=None)
    bot.send_photo = AsyncMock()

    chat = SimpleNamespace(chat_id=-1011, title="锁异常群", timezone="UTC", language="zh-CN", bot_id=None, is_active=True)
    cfg = ChatReportConfig(chat_id=-1011, daily_enabled=True, min_messages=5)
    c_repo = AsyncMock()
    c_repo.get_chat.return_value = chat
    r_repo = AsyncMock()
    r_repo.list_enabled_chats.return_value = [(chat, cfg)]
    r_repo.get_config.return_value = cfg
    r_repo.mark_period_delivered = AsyncMock()

    broken_redis = AsyncMock()
    broken_redis.set.side_effect = ConnectionError("redis unreachable")

    worker = ReportWorker(
        bot=bot,
        session_factory=FakeSessionFactory(AsyncMock()),
        redis_client=broken_redis,
        r_repo=r_repo,
        c_repo=c_repo,
        aggregator=_make_mock_aggregator(_make_sample_report(-1011, total_messages=20)),
    )
    t_utc = datetime(2026, 12, 27, 0, 10, tzinfo=UTC)
    assert await worker.run_once(now_utc=t_utc) == 0
    bot.send_photo.assert_not_awaited()
    r_repo.mark_period_delivered.assert_not_awaited()

    # Redis 恢复后同一零点窗口内正常补发
    worker.redis_client = FakeRedis()
    assert await worker.run_once(now_utc=t_utc) == 1
    bot.send_photo.assert_awaited_once()
    r_repo.mark_period_delivered.assert_awaited_once()


@pytest.mark.asyncio
async def test_report_worker_forbidden_and_triple_overlap_stops_on_first_failure():
    """P1 回归：Bot 被踢时静默跳过并落游标；三报重叠若首报失败立即中止同群后续周期。"""
    bot = AsyncMock()
    bot.get_chat.return_value = SimpleNamespace(username=None)
    bot.send_photo = AsyncMock(
        side_effect=TelegramForbiddenError(method=AsyncMock(), message="Forbidden: bot was kicked")
    )

    chat = SimpleNamespace(chat_id=-1009, title="被踢群", timezone="UTC", language="zh-CN", bot_id=None, is_active=True)
    cfg = ChatReportConfig(chat_id=-1009, daily_enabled=True, weekly_enabled=True, monthly_enabled=True, min_messages=5)
    c_repo = AsyncMock()
    c_repo.get_chat.return_value = chat
    r_repo = AsyncMock()
    r_repo.list_enabled_chats.return_value = [(chat, cfg)]
    r_repo.get_config.return_value = cfg
    r_repo.mark_period_delivered = AsyncMock()

    worker = ReportWorker(
        bot=bot,
        session_factory=FakeSessionFactory(AsyncMock()),
        redis_client=FakeRedis(),
        r_repo=r_repo,
        c_repo=c_repo,
        aggregator=_make_mock_aggregator(_make_sample_report(-1009, total_messages=20)),
    )
    # 2026-06-01 是周一且为 1 号（日+周+月三报重叠）
    triple_utc = datetime(2026, 6, 1, 0, 10, tzinfo=UTC)
    assert await worker.run_once(now_utc=triple_utc) == 0
    # 仅尝试第 1 份（日报），被踢进入退避后立刻跳出，不继续轰炸周报和月报
    assert bot.send_photo.await_count == 1
    r_repo.mark_period_delivered.assert_awaited_once()
    assert worker._is_in_backoff(-1009) is True


@pytest.mark.asyncio
async def test_report_worker_rechecks_chat_active_and_toggle_before_send():
    """P2 回归：入队后若群被停用或超管关闭了开关，复核阶段自动中止不发图。"""
    bot = AsyncMock()
    chat = SimpleNamespace(chat_id=-1010, title="已停用群", timezone="UTC", language="zh-CN", bot_id=None, is_active=False)
    cfg = ChatReportConfig(chat_id=-1010, daily_enabled=True, min_messages=5)

    c_repo = AsyncMock()
    c_repo.get_chat.return_value = chat
    r_repo = AsyncMock()
    r_repo.list_enabled_chats.return_value = [(chat, cfg)]
    r_repo.get_config.return_value = cfg

    worker = ReportWorker(
        bot=bot,
        session_factory=FakeSessionFactory(AsyncMock()),
        redis_client=FakeRedis(),
        r_repo=r_repo,
        c_repo=c_repo,
        aggregator=_make_mock_aggregator(_make_sample_report(-1010, total_messages=30)),
    )
    assert await worker.run_once(now_utc=datetime(2026, 12, 27, 0, 10, tzinfo=UTC)) == 0
    bot.send_photo.assert_not_awaited()


@pytest.mark.asyncio
async def test_report_worker_skips_quiet_chat_and_marks_cursor():
    bot = AsyncMock()
    chat = SimpleNamespace(chat_id=-1002, title="安静群", timezone="UTC", language="en", bot_id=None, is_active=True)
    cfg = ChatReportConfig(chat_id=-1002, daily_enabled=True, min_messages=20)

    c_repo = AsyncMock()
    c_repo.get_chat.return_value = chat
    r_repo = AsyncMock()
    r_repo.list_enabled_chats.return_value = [(chat, cfg)]
    r_repo.get_config.return_value = cfg
    r_repo.mark_period_delivered = AsyncMock()

    worker = ReportWorker(
        bot=bot,
        session_factory=FakeSessionFactory(AsyncMock()),
        redis_client=FakeRedis(),
        r_repo=r_repo,
        c_repo=c_repo,
        aggregator=_make_mock_aggregator(_make_sample_report(-1002, total_messages=5)),
    )
    sent = await worker.run_once(now_utc=datetime(2026, 12, 27, 0, 10, tzinfo=UTC))
    assert sent == 0
    bot.send_photo.assert_not_awaited()
    r_repo.mark_period_delivered.assert_awaited_once()


@pytest.mark.asyncio
async def test_report_worker_backoff_on_failure_and_stops_promptly():
    bot = AsyncMock()
    bot.get_chat.return_value = SimpleNamespace(username=None)
    bot.send_photo = AsyncMock(side_effect=RuntimeError("telegram down"))

    chat = SimpleNamespace(chat_id=-1003, title="故障群", timezone="UTC", language="zh-CN", bot_id=None, is_active=True)
    cfg = ChatReportConfig(chat_id=-1003, daily_enabled=True, min_messages=5)

    c_repo = AsyncMock()
    c_repo.get_chat.return_value = chat
    r_repo = AsyncMock()
    r_repo.list_enabled_chats.return_value = [(chat, cfg)]
    r_repo.get_config.return_value = cfg
    r_repo.mark_period_delivered = AsyncMock()

    redis_fake = FakeRedis()
    worker = ReportWorker(
        bot=bot,
        session_factory=FakeSessionFactory(AsyncMock()),
        redis_client=redis_fake,
        r_repo=r_repo,
        c_repo=c_repo,
        aggregator=_make_mock_aggregator(_make_sample_report(-1003, total_messages=30)),
        poll_interval=60.0,
    )
    t_utc = datetime(2026, 12, 27, 0, 10, tzinfo=UTC)
    assert await worker.run_once(now_utc=t_utc) == 0
    r_repo.mark_period_delivered.assert_not_awaited()
    assert worker._is_in_backoff(-1003) is True
    assert not redis_fake.data

    entered = asyncio.Event()

    async def _fake_once() -> int:
        entered.set()
        return 0

    worker.run_once = _fake_once  # type: ignore[method-assign]
    task = asyncio.create_task(worker.run())
    await asyncio.wait_for(entered.wait(), timeout=1.0)
    await asyncio.sleep(0)
    t0 = time.monotonic()
    worker.stop()
    await asyncio.wait_for(task, timeout=0.5)
    assert time.monotonic() - t0 < 0.3


def test_parse_report_type_arg_aliases():
    assert parse_report_type_arg("") == REPORT_TYPE_DAILY
    assert parse_report_type_arg("daily") == REPORT_TYPE_DAILY
    assert parse_report_type_arg("DAILY") == REPORT_TYPE_DAILY
    assert parse_report_type_arg("weekly") == REPORT_TYPE_WEEKLY
    assert parse_report_type_arg("monthly") == REPORT_TYPE_MONTHLY
    assert parse_report_type_arg("daily extra") is None
    assert parse_report_type_arg("unknown_arg") is None


@pytest.mark.asyncio
async def test_report_command_filter_routing_and_permissions():
    flt = ReportCommandFilter()
    bot = AsyncMock()
    bot.id = 7001
    bot.me.return_value = SimpleNamespace(username="chimey_bot")
    redis_fake = FakeRedis()
    redis_fake.data["tg:chat:-1001:is_active"] = "1"
    redis_fake.data["tg:chat:-1001:bot_id"] = "7001"

    def _msg(text: str, *, chat_type: str = "supergroup", is_bot: bool = False, anon: bool = False):
        m = MagicMock()
        m.chat = MagicMock(id=-1001, type=chat_type, title="G")
        m.text = text
        m.sender_chat = MagicMock(id=-1001) if anon else None
        m.from_user = None if anon else MagicMock(id=42, is_bot=is_bot)
        return m

    with patch("src.bot.handlers.report.bot_manager.is_bot_active", return_value=True):
        assert await flt(_msg("/report"), bot, redis_client=redis_fake) is True
        assert await flt(_msg("/report@chimey_bot weekly"), bot, redis_client=redis_fake) is True
        assert await flt(_msg("/report@other_bot"), bot, redis_client=redis_fake) is False
        assert await flt(_msg("/report", is_bot=True), bot, redis_client=redis_fake) is False
        assert await flt(_msg("/report", anon=True), bot, redis_client=redis_fake) is True
        assert await flt(_msg("/report", chat_type="private"), bot, redis_client=redis_fake) is False


@pytest.mark.asyncio
async def test_group_report_command_html_usage_empty_cooldown_and_switcher():
    """回归：用法提示与空数据不二次转义、手动命令统一 current_period=True 且附切换按钮回调。"""
    from src.bot.handlers.report import cb_group_report_switch

    bot = AsyncMock()
    bot.id = 7001
    bot.send_photo = AsyncMock()
    bot.send_message = AsyncMock()

    chat_repo = AsyncMock()
    chat_repo.get_chat.return_value = SimpleNamespace(chat_id=-1001, language="zh-CN")
    redis_fake = FakeRedis()

    # 1. 非法参数 -> 原生 HTML 用法提示 + 快捷按钮
    bad_msg = MagicMock(chat=MagicMock(id=-1001, username="demo"), message_id=70, text="/report invalid", from_user=MagicMock(id=10, language_code="zh-CN"))
    await cmd_group_report(bad_msg, bot, FakeSessionFactory(AsyncMock()), redis_client=redis_fake, chat_repo=chat_repo)
    usage_sent = bot.send_message.await_args.kwargs["text"]
    assert "<b>群聊报告用法</b>" in usage_sent
    assert "&lt;b&gt;" not in usage_sent
    usage_kb = bot.send_message.await_args.kwargs["reply_markup"]
    assert [b.callback_data for b in usage_kb.inline_keyboard[0]] == [
        "rpt:gen:daily", "rpt:gen:weekly", "rpt:gen:monthly"
    ]

    # 2. 空时段 -> 原生 HTML + 快捷按钮，且释放冷却不锁群
    empty_redis = FakeRedis()
    empty_msg = MagicMock(chat=MagicMock(id=-1001, username="demo"), message_id=71, text="/report weekly", from_user=MagicMock(id=10, language_code="zh-CN"))
    empty_agg = _make_mock_aggregator(_make_sample_report(-1001, total_messages=0, report_type=REPORT_TYPE_WEEKLY))
    await cmd_group_report(
        empty_msg,
        bot,
        FakeSessionFactory(AsyncMock()),
        redis_client=empty_redis,
        chat_repo=chat_repo,
        aggregator=empty_agg,
    )
    assert empty_agg.build_report.await_args.kwargs["report_type"] == REPORT_TYPE_WEEKLY
    assert empty_agg.build_report.await_args.kwargs["current_period"] is True
    assert "tg:report:cmd_cd:-1001" not in empty_redis.data
    empty_sent = bot.send_message.await_args.kwargs["text"]
    assert "<b>群聊周报</b>" in empty_sent
    assert "&lt;b&gt;" not in empty_sent
    empty_kb = bot.send_message.await_args.kwargs["reply_markup"]
    assert [b.callback_data for b in empty_kb.inline_keyboard[0]] == [
        "rpt:gen:daily", "rpt:gen:weekly", "rpt:gen:monthly"
    ]

    # 3. 正常请求发图（附切换按钮） + 冷却拦截
    ok_msg = MagicMock(chat=MagicMock(id=-1001, username="demo"), message_id=77, text="/report daily", from_user=MagicMock(id=10, language_code="zh-CN"))
    agg = _make_mock_aggregator(_make_sample_report(-1001, total_messages=25, report_type=REPORT_TYPE_DAILY))
    cd_redis = FakeRedis()
    await cmd_group_report(ok_msg, bot, FakeSessionFactory(AsyncMock()), redis_client=cd_redis, chat_repo=chat_repo, aggregator=agg)
    assert agg.build_report.await_args.kwargs["report_type"] == REPORT_TYPE_DAILY
    assert agg.build_report.await_args.kwargs["current_period"] is True
    bot.send_photo.assert_awaited_once()
    sent_kb = bot.send_photo.await_args.kwargs["reply_markup"]
    assert [b.callback_data for b in sent_kb.inline_keyboard[0]] == [
        "rpt:gen:daily", "rpt:gen:weekly", "rpt:gen:monthly"
    ]

    bot.send_message.reset_mock()
    await cmd_group_report(ok_msg, bot, FakeSessionFactory(AsyncMock()), redis_client=cd_redis, chat_repo=chat_repo, aggregator=agg)
    assert bot.send_photo.await_count == 1
    bot.send_message.assert_awaited_once()

    # 4. 点击切换按钮 -> 冷却中弹窗拦截；无冷却时新发当前月报卡片；空数据弹窗提示并释放冷却；异常结束 spinner 并释放冷却
    with patch("src.bot.handlers.report.bot_manager.is_bot_active", return_value=True):
        cd_redis.data["tg:chat:-1001:is_active"] = "1"
        cd_redis.data["tg:chat:-1001:bot_id"] = "7001"
        cb_cd = MagicMock(
            data="rpt:gen:monthly",
            from_user=SimpleNamespace(id=10, is_bot=False, language_code="zh-CN"),
            message=MagicMock(chat=MagicMock(id=-1001, type="supergroup", username="demo", title="Demo")),
            answer=AsyncMock(),
        )
        await cb_group_report_switch(cb_cd, bot, FakeSessionFactory(AsyncMock()), redis_client=cd_redis, chat_repo=chat_repo, aggregator=agg)
        assert cb_cd.answer.await_args.kwargs["show_alert"] is True
        assert bot.send_photo.await_count == 1

        # 多 Bot 重指派后旧 Bot 忽略回调不发卡
        reassigned_redis = FakeRedis()
        reassigned_redis.data["tg:chat:-1001:is_active"] = "1"
        reassigned_redis.data["tg:chat:-1001:bot_id"] = "9999"
        cb_old_bot = MagicMock(
            data="rpt:gen:monthly",
            from_user=SimpleNamespace(id=10, is_bot=False, language_code="zh-CN"),
            message=MagicMock(chat=MagicMock(id=-1001, type="supergroup", username="demo", title="Demo")),
            answer=AsyncMock(),
        )
        await cb_group_report_switch(cb_old_bot, bot, FakeSessionFactory(AsyncMock()), redis_client=reassigned_redis, chat_repo=chat_repo, aggregator=agg)
        cb_old_bot.answer.assert_awaited_once()
        assert bot.send_photo.await_count == 1

        fresh_redis = FakeRedis()
        fresh_redis.data["tg:chat:-1001:is_active"] = "1"
        fresh_redis.data["tg:chat:-1001:bot_id"] = "7001"
        agg_m = _make_mock_aggregator(_make_sample_report(-1001, total_messages=30, report_type=REPORT_TYPE_MONTHLY))
        cb_ok = MagicMock(
            data="rpt:gen:monthly",
            from_user=SimpleNamespace(id=10, is_bot=False, language_code="zh-CN"),
            message=MagicMock(chat=MagicMock(id=-1001, type="supergroup", username="demo", title="Demo")),
            answer=AsyncMock(),
        )
        await cb_group_report_switch(cb_ok, bot, FakeSessionFactory(AsyncMock()), redis_client=fresh_redis, chat_repo=chat_repo, aggregator=agg_m)
        assert agg_m.build_report.await_args.kwargs["report_type"] == REPORT_TYPE_MONTHLY
        assert agg_m.build_report.await_args.kwargs["current_period"] is True
        assert bot.send_photo.await_count == 2
        assert bot.send_photo.await_args.kwargs["reply_to_message_id"] is None

        empty_redis.data["tg:chat:-1001:is_active"] = "1"
        empty_redis.data["tg:chat:-1001:bot_id"] = "7001"
        cb_empty = MagicMock(
            data="rpt:gen:daily",
            from_user=SimpleNamespace(id=10, is_bot=False, language_code="zh-CN"),
            message=MagicMock(chat=MagicMock(id=-1001, type="supergroup", username="demo", title="Demo")),
            answer=AsyncMock(),
        )
        await cb_group_report_switch(
            cb_empty,
            bot,
            FakeSessionFactory(AsyncMock()),
            redis_client=empty_redis,
            chat_repo=chat_repo,
            aggregator=_make_mock_aggregator(_make_sample_report(-1001, total_messages=0, report_type=REPORT_TYPE_DAILY)),
        )
        assert cb_empty.answer.await_args.kwargs["show_alert"] is True
        assert "群聊日报" in cb_empty.answer.await_args.args[0]
        assert "tg:report:cmd_cd:-1001" not in empty_redis.data

        err_redis = FakeRedis()
        err_redis.data["tg:chat:-1001:is_active"] = "1"
        err_redis.data["tg:chat:-1001:bot_id"] = "7001"
        err_agg = AsyncMock()
        err_agg.build_report.side_effect = RuntimeError("db boom")
        cb_err = MagicMock(
            data="rpt:gen:daily",
            from_user=SimpleNamespace(id=10, is_bot=False, language_code="zh-CN"),
            message=MagicMock(chat=MagicMock(id=-1001, type="supergroup", username="demo", title="Demo")),
            answer=AsyncMock(),
        )
        with pytest.raises(RuntimeError, match="db boom"):
            await cb_group_report_switch(cb_err, bot, FakeSessionFactory(AsyncMock()), redis_client=err_redis, chat_repo=chat_repo, aggregator=err_agg)
        cb_err.answer.assert_awaited_once()
        assert "tg:report:cmd_cd:-1001" not in err_redis.data


@pytest.mark.asyncio
async def test_admin_report_panel_toggle_min_input_missing_chat_and_preview():
    chat = SimpleNamespace(
        chat_id=-1005, title="运营群", timezone="Asia/Shanghai", is_active=True,
        proactive_enabled=False, proactive_mode="all", system_prompt=None,
        persona_preset_id=None, persona_preset=None, user_memory_mode="off", bot_id=None,
    )
    cfg = ChatReportConfig(chat_id=-1005, daily_enabled=True, weekly_enabled=False, monthly_enabled=True, min_messages=15)

    kb = _build_chat_menu_keyboard(chat, report_cfg=cfg, locale="zh-CN")
    btn_datas = [btn.callback_data for row in kb.inline_keyboard for btn in row]
    assert "adm:rpt:-1005" in btn_datas

    chat_repo = AsyncMock()
    chat_repo.get_chat.return_value = chat
    r_repo = AsyncMock()
    r_repo.get_config.return_value = cfg
    r_repo.upsert_config.return_value = cfg
    fsm = _make_fsm()

    cb_menu = _make_callback("adm:rpt:-1005")
    await cb_admin_report_menu(cb_menu, fsm, FakeSessionFactory(AsyncMock()), chat_repo=chat_repo, r_repo=r_repo)
    cb_menu.message.edit_text.assert_awaited_once()

    cb_tg = _make_callback("adm:rpt_tg:-1005:weekly")
    await cb_admin_report_toggle(cb_tg, fsm, FakeSessionFactory(AsyncMock()), chat_repo=chat_repo, r_repo=r_repo)
    assert r_repo.upsert_config.await_args.kwargs == {"weekly_enabled": True}

    cb_min = _make_callback("adm:rpt_min:-1005")
    await cb_admin_report_min_prompt(cb_min, fsm)
    assert await fsm.get_state() == AdminReportInputState.waiting_min_messages

    # 群已删除时先查群再拦截，不调用 upsert_config 防外键违例
    missing_chat_repo = AsyncMock()
    missing_chat_repo.get_chat.return_value = None
    r_repo.upsert_config.reset_mock()
    msg_in = MagicMock(text="25", chat=MagicMock(id=999), from_user=MagicMock(id=999, language_code="zh-CN"), bot=AsyncMock())
    await handle_admin_report_min_input(msg_in, fsm, FakeSessionFactory(AsyncMock()), chat_repo=missing_chat_repo, r_repo=r_repo)
    r_repo.upsert_config.assert_not_awaited()

    # 正常群组保存门槛
    await cb_admin_report_min_prompt(cb_min, fsm)
    await handle_admin_report_min_input(msg_in, fsm, FakeSessionFactory(AsyncMock()), chat_repo=chat_repo, r_repo=r_repo)
    assert r_repo.upsert_config.await_args.kwargs == {"min_messages": 25}
    assert await fsm.get_state() is None

    # 超管私聊即时预览日/周/月报 -> 统一传 current_period=True 且不挂群切换按钮
    bot_prev = AsyncMock()
    bot_prev.get_chat.return_value = SimpleNamespace(username="ops_group")
    bot_prev.send_photo = AsyncMock()
    bot_prev.send_message = AsyncMock()
    for rtype in (REPORT_TYPE_DAILY, REPORT_TYPE_WEEKLY, REPORT_TYPE_MONTHLY):
        cb_prev = _make_callback(f"adm:rpt_prev:-1005:{rtype}", bot=bot_prev)
        agg = _make_mock_aggregator(_make_sample_report(-1005, total_messages=55, report_type=rtype))
        await cb_admin_report_preview(cb_prev, fsm, FakeSessionFactory(AsyncMock()), chat_repo=chat_repo, aggregator=agg)
        assert agg.build_report.await_args.kwargs["report_type"] == rtype
        assert agg.build_report.await_args.kwargs["current_period"] is True
        assert bot_prev.send_photo.await_args.kwargs["chat_id"] == 999
        assert "reply_markup" not in bot_prev.send_photo.await_args.kwargs
    assert bot_prev.send_photo.await_count == 3

    # 空数据提示名称与类型一致
    cb_empty = _make_callback("adm:rpt_prev:-1005:daily", bot=bot_prev)
    agg_empty = _make_mock_aggregator(_make_sample_report(-1005, total_messages=0, report_type=REPORT_TYPE_DAILY))
    await cb_admin_report_preview(cb_empty, fsm, FakeSessionFactory(AsyncMock()), chat_repo=chat_repo, aggregator=agg_empty)
    assert "群聊日报" in bot_prev.send_message.await_args.kwargs["text"]
