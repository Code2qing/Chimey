"""群聊零成本定期报告核心逻辑单元测试（周期窗口、热词清洗、统计聚合与 Pillow PNG 渲染）。"""

from __future__ import annotations

import asyncio
import io
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from aiogram.exceptions import TelegramBadRequest
from PIL import Image

from src.services.report.aggregator import ReportAggregatorService
from src.services.report.constants import (
    REPORT_TYPE_DAILY,
    REPORT_TYPE_MONTHLY,
    REPORT_TYPE_WEEKLY,
)
from src.services.report.delivery import send_report_card
from src.services.report.fonts import (
    load_font,
    sanitize_card_text,
    truncate_to_width,
    wrap_text_lines,
)
from src.services.report.keywords import extract_hot_keywords
from src.services.report.period import evaluate_due_scheduled_reports, resolve_report_period
from src.services.report.renderer import CARD_WIDTH, render_report_card
from src.services.report.types import (
    BadgeHolder,
    GroupReportData,
    HotWordStat,
    MostRepliedMessage,
    ReplyPairStat,
    ReportHighlights,
    SpeakerStat,
)
from tests.conftest import FakeSessionFactory


def test_resolve_periods_across_timezones_and_year_rollover():
    # 2026-01-01 00:15 Asia/Shanghai == 2025-12-31 16:15 UTC
    now_utc = datetime(2026, 1, 1, 0, 15, tzinfo=UTC)  # UTC 00:15 -> Shanghai 08:15
    daily = resolve_report_period(REPORT_TYPE_DAILY, "Asia/Shanghai", now_utc=now_utc)
    assert daily.period_key == "2025-12-31"
    assert daily.bucket_kind == "hour"
    assert daily.bucket_count == 24
    # Shanghai 2025-12-31 00:00 == UTC 2025-12-30 16:00
    assert daily.start_utc == datetime(2025, 12, 30, 16, 0, tzinfo=UTC)
    assert daily.end_utc == datetime(2025, 12, 31, 16, 0, tzinfo=UTC)

    monthly = resolve_report_period(REPORT_TYPE_MONTHLY, "Asia/Shanghai", now_utc=now_utc)
    assert monthly.period_key == "2025-12"
    assert monthly.bucket_kind == "day"
    assert monthly.bucket_count == 31

    # 2024 闰年 3 月 1 日触发上月月报应为 29 天
    leap_utc = datetime(2024, 3, 1, 0, 10, tzinfo=UTC)
    leap_monthly = resolve_report_period(REPORT_TYPE_MONTHLY, "UTC", now_utc=leap_utc)
    assert leap_monthly.period_key == "2024-02"
    assert leap_monthly.bucket_count == 29

    # 周报对齐完整自然周（周一 00:00 至下周一 00:00）
    monday_utc = datetime(2026, 6, 1, 0, 5, tzinfo=UTC)  # 2026-06-01 is Monday AND 1st of month!
    weekly = resolve_report_period(REPORT_TYPE_WEEKLY, "UTC", now_utc=monday_utc)
    assert weekly.period_key == "2026-W22"
    assert weekly.bucket_kind == "isodow"
    assert weekly.bucket_count == 7
    assert weekly.start_utc == datetime(2026, 5, 25, 0, 0, tzinfo=UTC)
    assert weekly.end_utc == datetime(2026, 6, 1, 0, 0, tzinfo=UTC)

    # 跨年 ISO 周标签结束日期必须带年份 (2025-01-06 周一 -> 上周 2024-12-30 ~ 2025-01-05)
    cross_year_mon = datetime(2025, 1, 6, 0, 10, tzinfo=UTC)
    cross_weekly = resolve_report_period(REPORT_TYPE_WEEKLY, "UTC", now_utc=cross_year_mon)
    assert cross_weekly.period_key == "2025-W01"
    assert cross_weekly.date_range_label == "2024-12-30 ~ 2025-01-05"

    # America/New_York 夏令时春跳日 (2026-03-08 仅 23 小时) 日报跨度精确为 23 小时
    dst_spring = datetime(2026, 3, 9, 4, 15, tzinfo=UTC)  # EDT 00:15
    dst_daily = resolve_report_period(REPORT_TYPE_DAILY, "America/New_York", now_utc=dst_spring)
    assert dst_daily.period_key == "2026-03-08"
    assert (dst_daily.end_utc - dst_daily.start_utc).total_seconds() == 23 * 3600

    # current_period=True：日/周/月均取当前进行中周期（report_type 保持原值，period_key 带 -live）
    cur_ref = datetime(2026, 12, 27, 15, 20, tzinfo=UTC)
    cur_d = resolve_report_period(REPORT_TYPE_DAILY, "UTC", now_utc=cur_ref, current_period=True)
    assert cur_d.report_type == REPORT_TYPE_DAILY
    assert cur_d.period_key == "2026-12-27-live"
    assert cur_d.start_utc == datetime(2026, 12, 27, 0, 0, tzinfo=UTC)
    assert cur_d.end_utc == cur_ref
    assert cur_d.prev_start_utc == datetime(2026, 12, 26, 0, 0, tzinfo=UTC)
    assert cur_d.prev_end_utc == datetime(2026, 12, 26, 15, 20, tzinfo=UTC)
    assert cur_d.date_range_label == "2026-12-27 00:00–15:20"

    cur_w = resolve_report_period(REPORT_TYPE_WEEKLY, "UTC", now_utc=cur_ref, current_period=True)
    assert cur_w.report_type == REPORT_TYPE_WEEKLY
    assert cur_w.period_key == "2026-W52-live"
    assert cur_w.start_utc == datetime(2026, 12, 21, 0, 0, tzinfo=UTC)
    assert cur_w.end_utc == cur_ref
    assert cur_w.prev_start_utc == datetime(2026, 12, 14, 0, 0, tzinfo=UTC)
    assert cur_w.prev_end_utc == datetime(2026, 12, 20, 15, 20, tzinfo=UTC)
    assert cur_w.date_range_label == "2026-12-21 ~ 12-27 15:20"

    # 3 月 31 日当前月报对比 2 月时，prev_end 必须截断在 3 月 1 日 00:00（不越界进入本月）
    mar31 = datetime(2026, 3, 31, 10, 0, tzinfo=UTC)
    cur_m = resolve_report_period(REPORT_TYPE_MONTHLY, "UTC", now_utc=mar31, current_period=True)
    assert cur_m.report_type == REPORT_TYPE_MONTHLY
    assert cur_m.period_key == "2026-03-live"
    assert cur_m.bucket_count == 31
    assert cur_m.start_utc == datetime(2026, 3, 1, 0, 0, tzinfo=UTC)
    assert cur_m.prev_start_utc == datetime(2026, 2, 1, 0, 0, tzinfo=UTC)
    assert cur_m.prev_end_utc == datetime(2026, 3, 1, 0, 0, tzinfo=UTC)

    # 跨年当前周报（2025-01-01 周三，周一在 2024-12-30）结束日期带年份且 key 为 2025-W01-live
    jan1 = datetime(2025, 1, 1, 12, 0)  # 顺带验证 naive now_utc 按 UTC 处理
    cur_w_ny = resolve_report_period(REPORT_TYPE_WEEKLY, "UTC", now_utc=jan1, current_period=True)
    assert cur_w_ny.period_key == "2025-W01-live"
    assert cur_w_ny.date_range_label == "2024-12-30 ~ 2025-01-01 12:00"

    # America/New_York 夏令时春跳日 (2026-03-08) 当日 12:00 EDT 实际已过 11 小时，同比昨日应按真实秒数对齐
    dst_cur = resolve_report_period(
        REPORT_TYPE_DAILY, "America/New_York", now_utc=datetime(2026, 3, 8, 16, 0, tzinfo=UTC), current_period=True
    )
    assert (dst_cur.end_utc - dst_cur.start_utc) == (dst_cur.prev_end_utc - dst_cur.prev_start_utc)

    # America/New_York 夏令时秋退日 (2026-11-01 23:30 EST 实际已过 24.5h)，同比昨日 24h 应钳位在当日 00:00
    dst_fall = resolve_report_period(
        REPORT_TYPE_DAILY, "America/New_York", now_utc=datetime(2026, 11, 2, 4, 30, tzinfo=UTC), current_period=True
    )
    assert dst_fall.prev_end_utc == dst_fall.start_utc


def test_evaluate_due_scheduled_reports_midnight_window_and_triple_overlap():
    # 2026-06-01 是周一且是 1 号！在 Asia/Shanghai 00:10 (UTC 前一天 16:10) 应同时触发日/周/月报
    cfg = SimpleNamespace(
        daily_enabled=True,
        weekly_enabled=True,
        monthly_enabled=True,
        last_daily_period=None,
        last_weekly_period=None,
        last_monthly_period=None,
    )
    triple_utc = datetime(2026, 5, 31, 16, 10, tzinfo=UTC)
    due = evaluate_due_scheduled_reports(cfg, "Asia/Shanghai", now_utc=triple_utc)
    assert [p.report_type for p in due] == [
        REPORT_TYPE_DAILY,
        REPORT_TYPE_WEEKLY,
        REPORT_TYPE_MONTHLY,
    ]
    assert [p.period_key for p in due] == ["2026-05-31", "2026-W22", "2026-05"]

    # 标记已发后同一窗口内不再触发
    cfg.last_daily_period = "2026-05-31"
    cfg.last_weekly_period = "2026-W22"
    cfg.last_monthly_period = "2026-05"
    assert evaluate_due_scheduled_reports(cfg, "Asia/Shanghai", now_utc=triple_utc) == []

    # 非零点时段（例如本地 01:05 或 15:00）不触发
    cfg.last_daily_period = None
    assert evaluate_due_scheduled_reports(
        cfg, "Asia/Shanghai", now_utc=datetime(2026, 5, 31, 17, 5, tzinfo=UTC)
    ) == []

    # 非周一且非 1 号只触发日报
    tuesday_utc = datetime(2026, 6, 1, 16, 20, tzinfo=UTC)  # Shanghai 2026-06-02 00:20 (Tue)
    cfg.last_daily_period = None
    cfg.last_weekly_period = None
    cfg.last_monthly_period = None
    due_tue = evaluate_due_scheduled_reports(cfg, "Asia/Shanghai", now_utc=tuesday_utc)
    assert [p.report_type for p in due_tue] == [REPORT_TYPE_DAILY]


def test_extract_hot_keywords_filters_noise_and_caps_spam():
    texts = [
        "[图片] https://example.com/test @alice /report@mychimeybot /report 123456",
        "部署 PostgreSQL 迁移成功，PostgreSQL 性能提升明显",
        "部署 PostgreSQL 集群太丝滑了",
        "今晚去喝拿铁咖啡，咖啡咖啡咖啡咖啡咖啡咖啡咖啡咖啡",  # 单条刷屏最多计 2 次
        "哈哈哈 我们 这个 那个 可以 没有 什么",
        "大家今天测试部署流程顺便买杯咖啡",
    ]
    words = extract_hot_keywords(texts, limit=8)
    word_map = {w.word: w.count for w in words}
    assert "postgresql" in word_map
    assert "部署" in word_map
    assert "咖啡" in word_map
    # 单条消息里 8 个“咖啡”被限频为 2 + 另一条 1 = 3
    assert word_map["咖啡"] == 3
    assert "https" not in word_map
    assert "图片" not in word_map
    assert "哈哈哈" not in word_map
    assert "mychimeybot" not in word_map


def test_font_sanitization_and_truncation(tmp_path, monkeypatch):
    assert sanitize_card_text("Alice 🚀🔥 工程师✨") == "Alice 工程师"
    assert sanitize_card_text("🔥🔥🔥", fallback="Member") == "Member"
    reg_font = load_font(18, bold=False)
    bold_font = load_font(18, bold=True)
    # 确认默认优先命中仓库内置的思源黑体 Regular + Bold
    assert hasattr(reg_font, "path") and "NotoSansSC-Regular.otf" in str(reg_font.path)
    assert hasattr(bold_font, "path") and "NotoSansSC-Bold.otf" in str(bold_font.path)
    clipped = truncate_to_width("这是一个非常非常非常非常长的群聊名称需要被精准截断", reg_font, 120)
    assert clipped.endswith("…")
    lines = wrap_text_lines("PostgreSQL 18 迁移指南与 pgvector HNSW 迭代扫描实测对比分析记录", reg_font, 180, max_lines=2)
    assert 1 <= len(lines) <= 2

    # 损坏的 REPORT_FONT_PATH 应顺延回落至内置思源黑体，而非无中文的默认位图字体
    bad_font = tmp_path / "broken.otf"
    bad_font.write_bytes(b"not-a-valid-font")
    monkeypatch.setenv("REPORT_FONT_PATH", str(bad_font))
    load_font.cache_clear()
    try:
        fallback_font = load_font(19, bold=True)
        assert hasattr(fallback_font, "path") and "NotoSansSC-Bold.otf" in str(fallback_font.path)
    finally:
        monkeypatch.delenv("REPORT_FONT_PATH", raising=False)
        load_font.cache_clear()


@pytest.mark.asyncio
async def test_aggregator_builds_full_and_empty_reports():
    fake_chat = SimpleNamespace(chat_id=-100123456, title="技术交流群", timezone="Asia/Shanghai", language="zh-CN")
    chat_repo = AsyncMock()
    chat_repo.get_chat.return_value = fake_chat

    r_repo = AsyncMock()
    r_repo.get_period_overview.return_value = {
        "total_messages": 100,
        "active_users": 8,
        "reply_count": 35,
        "photo_count": 10,
        "sticker_count": 5,
        "voice_count": 2,
        "video_count": 1,
        "document_count": 2,
    }
    r_repo.count_period_messages.return_value = 80
    r_repo.get_top_speakers.return_value = [
        {"user_id": 1, "display_name": "张三", "count": 40},
        {"user_id": 2, "display_name": "Alice", "count": 25},
    ]
    r_repo.get_activity_buckets.return_value = {10: 15, 22: 32}
    r_repo.get_time_window_top_speaker.side_effect = [
        {"user_id": 1, "display_name": "张三", "count": 12},
        {"user_id": 2, "display_name": "Alice", "count": 6},
    ]
    r_repo.get_top_media_sharer.return_value = {"user_id": 2, "display_name": "Alice", "count": 7}
    r_repo.get_most_replied_message.return_value = {
        "message_id": 888,
        "user_id": 1,
        "display_name": "张三",
        "text": "今晚部署新版本吗？",
        "reply_count": 9,
    }
    r_repo.get_top_reply_pair.return_value = {
        "user_a_id": 1,
        "user_b_id": 2,
        "user_a_name": "张三",
        "user_b_name": "Alice",
        "count": 14,
    }
    r_repo.fetch_text_samples.return_value = ["部署新版本", "部署成功", "迁移数据库", "数据库索引"]

    agg = ReportAggregatorService(r_repo=r_repo, c_repo=chat_repo)
    data = await agg.build_report(
        FakeSessionFactory(AsyncMock()),
        chat_id=-100123456,
        report_type=REPORT_TYPE_DAILY,
        now_utc=datetime(2026, 12, 27, 0, 5, tzinfo=UTC),
    )
    assert data is not None
    assert data.total_messages == 100
    assert data.delta_pct == 25.0
    assert data.media_total == 20
    assert data.reply_rate_pct == 35.0
    assert data.peak_bucket_index == 22
    assert data.peak_count == 32
    assert data.active_buckets == 2
    assert data.top_speakers[0].share_pct == 40.0
    assert data.highlights.most_replied is not None
    assert data.highlights.most_replied.message_id == 888

    # 空时段不查排行/亮点/热词，直接返回零态报告
    r_repo_empty = AsyncMock()
    r_repo_empty.get_period_overview.return_value = {
        "total_messages": 0,
        "active_users": 0,
        "reply_count": 0,
        "photo_count": 0,
        "sticker_count": 0,
        "voice_count": 0,
        "video_count": 0,
        "document_count": 0,
    }
    r_repo_empty.count_period_messages.return_value = 0
    agg_empty = ReportAggregatorService(r_repo=r_repo_empty, c_repo=chat_repo)
    empty_data = await agg_empty.build_report(
        FakeSessionFactory(AsyncMock()),
        chat_id=-100123456,
        report_type=REPORT_TYPE_DAILY,
        now_utc=datetime(2026, 12, 27, 0, 5, tzinfo=UTC),
    )
    assert empty_data is not None and empty_data.total_messages == 0
    r_repo_empty.get_top_speakers.assert_not_awaited()


@pytest.mark.parametrize(
    ("report_type", "locale"),
    [
        (REPORT_TYPE_DAILY, "zh-CN"),
        (REPORT_TYPE_WEEKLY, "en"),
        (REPORT_TYPE_MONTHLY, "zh-CN"),
    ],
)
def test_render_report_card_produces_valid_png_and_deeplink_caption(report_type: str, locale: str):
    now_utc = datetime(2026, 12, 27, 8, 30, tzinfo=UTC)
    period = resolve_report_period(report_type, "Asia/Shanghai", now_utc=now_utc)
    buckets = tuple((i * 7 + 3) % 45 for i in range(period.bucket_count))
    peak_idx = max(range(len(buckets)), key=lambda i: buckets[i])

    data = GroupReportData(
        chat_id=-1001987654321,
        chat_title="Chimey 研发群 🚀 <Admin>",
        timezone_str="Asia/Shanghai",
        locale=locale,
        period=period,
        total_messages=642,
        prev_total_messages=510,
        delta_pct=25.9,
        active_users=19,
        reply_count=214,
        reply_rate_pct=33.3,
        media_total=87,
        photo_count=41,
        sticker_count=28,
        voice_count=10,
        video_count=5,
        document_count=3,
        activity_buckets=buckets,
        peak_bucket_index=peak_idx,
        peak_count=buckets[peak_idx],
        active_buckets=sum(1 for b in buckets if b > 0),
        top_speakers=(
            SpeakerStat(1, "林清远 ✨", 168, 26.2),
            SpeakerStat(2, "Alex_Dev_Long_Username_Check", 132, 20.6),
            SpeakerStat(3, "阿木", 95, 14.8),
            SpeakerStat(4, "Mina", 74, 11.5),
            SpeakerStat(5, "陈工", 51, 7.9),
        ),
        hot_words=(
            HotWordStat("部署", 31),
            HotWordStat("pgvector", 24),
            HotWordStat("咖啡", 19),
            HotWordStat("卡片", 15),
            HotWordStat("索引", 12),
            HotWordStat("docker", 9),
        ),
        highlights=ReportHighlights(
            night_owl=BadgeHolder(1, "林清远 ✨", 29),
            early_bird=BadgeHolder(4, "Mina", 14),
            media_sharer=BadgeHolder(2, "Alex_Dev", 22),
            most_replied=MostRepliedMessage(
                message_id=4321,
                user_id=1,
                display_name="林清远",
                text="刚刚把零成本日报卡片渲染引擎写完了，大家看看这个暗金月报配色怎么样？",
                reply_count=18,
            ),
            top_pair=ReplyPairStat(1, 2, "林清远", "Alex", 27),
        ),
    )

    card = render_report_card(data, chat_username="chimey_dev")
    assert card.png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    with Image.open(io.BytesIO(card.png_bytes)) as img:
        assert img.width == CARD_WIDTH
        assert 1000 <= img.height <= 2200
        assert img.height / img.width >= 1.35  # 手机端竖版海报比例

    assert "https://t.me/chimey_dev/4321" in card.caption_html
    assert "&lt;Admin&gt;" in card.caption_html
    assert card.filename == f"chimey_{report_type}_{period.period_key}.png"
    assert card.fallback_html


@pytest.mark.asyncio
async def test_concurrent_render_thread_safety_and_delivery_html_fallback():
    """验证多线程并发渲染线程安全，以及渲染异常/群禁发图时降级原生 HTML 不被双重转义。"""
    period = resolve_report_period(REPORT_TYPE_DAILY, "Asia/Shanghai", now_utc=datetime(2026, 12, 27, 8, 0, tzinfo=UTC))
    data = GroupReportData(
        chat_id=-100999,
        chat_title="<script>&" + "超长群名" * 40,
        timezone_str="Asia/Shanghai",
        locale="zh-CN",
        period=period,
        total_messages=50,
        prev_total_messages=40,
        delta_pct=25.0,
        active_users=6,
        reply_count=12,
        reply_rate_pct=24.0,
        media_total=3,
        photo_count=3,
        sticker_count=0,
        voice_count=0,
        video_count=0,
        document_count=0,
        activity_buckets=(50,) + (0,) * 23,  # 峰值在首柱，验证防贴边逻辑
        peak_bucket_index=0,
        peak_count=50,
        active_buckets=1,
        top_speakers=(SpeakerStat(1, "昵称" * 40 + "<b>", 50, 100.0),),
        hot_words=(HotWordStat("测试", 8),),
        highlights=ReportHighlights(),
    )

    cards = await asyncio.gather(*[asyncio.to_thread(render_report_card, data) for _ in range(3)])
    assert len(cards) == 3
    for c in cards:
        assert c.png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
        assert len(c.caption_html) <= 1024
        assert "&lt;script&gt;" in c.caption_html

    from src.services.report.delivery import build_report_switcher_keyboard

    kb = build_report_switcher_keyboard("zh-CN")

    # 1. 渲染异常降级发送原生 HTML，不得把 <b> 二次转义为 &lt;b&gt;，且保留切换按钮
    bot = AsyncMock()
    bot.send_message = AsyncMock()
    with patch("src.services.report.delivery.render_report_card", side_effect=RuntimeError("boom")):
        await send_report_card(bot, -100999, data, disable_notification=True, reply_markup=kb)
    bot.send_message.assert_awaited_once()
    sent_text = bot.send_message.await_args.kwargs["text"]
    assert "<b>群聊日报</b>" in sent_text
    assert "&lt;b&gt;群聊日报" not in sent_text
    assert "&amp;lt;" not in sent_text
    assert bot.send_message.await_args.kwargs["disable_notification"] is True
    assert bot.send_message.await_args.kwargs["reply_markup"] is kb

    # 2. 群禁发图时自动降级发送 fallback_html（复用已渲染卡片，避免重复 Pillow 耗时，且保留切换按钮）
    bot2 = AsyncMock()
    bot2.send_photo = AsyncMock(
        side_effect=TelegramBadRequest(method=AsyncMock(), message="Bad Request: not enough rights to send photos")
    )
    bot2.send_message = AsyncMock()
    with patch("src.services.report.delivery.render_report_card", return_value=cards[0]):
        await send_report_card(bot2, -100999, data, reply_markup=kb)
    bot2.send_message.assert_awaited_once()
    fb_text = bot2.send_message.await_args.kwargs["text"]
    assert "<b>群聊日报</b>" in fb_text
    assert "&lt;b&gt;群聊日报" not in fb_text
    assert "&amp;lt;" not in fb_text
    assert bot2.send_message.await_args.kwargs["reply_markup"] is kb


@pytest.mark.asyncio
async def test_aggregator_sanitizes_invalid_timezone_before_sql():
    fake_chat = SimpleNamespace(chat_id=-1001, title="脏时区群", timezone="Invalid/Zone_XYZ", language="zh-CN")
    chat_repo = AsyncMock()
    chat_repo.get_chat.return_value = fake_chat
    r_repo = AsyncMock()
    r_repo.get_period_overview.return_value = {
        "total_messages": 10, "active_users": 2, "reply_count": 1,
        "photo_count": 0, "sticker_count": 0, "voice_count": 0, "video_count": 0, "document_count": 0,
    }
    r_repo.count_period_messages.return_value = 0
    r_repo.get_top_speakers.return_value = []
    r_repo.get_activity_buckets.return_value = {}
    r_repo.get_time_window_top_speaker.return_value = None
    r_repo.get_top_media_sharer.return_value = None
    r_repo.get_most_replied_message.return_value = None
    r_repo.get_top_reply_pair.return_value = None
    r_repo.fetch_text_samples.return_value = []

    agg = ReportAggregatorService(r_repo=r_repo, c_repo=chat_repo)
    data = await agg.build_report(FakeSessionFactory(AsyncMock()), chat_id=-1001, report_type=REPORT_TYPE_DAILY)
    assert data is not None
    assert data.timezone_str == "Asia/Shanghai"
    assert r_repo.get_activity_buckets.await_args.kwargs["timezone_str"] == "Asia/Shanghai"


def test_footer_avatar_fallback_recovery_and_truncation(tmp_path, monkeypatch):
    """验证页脚头像正常绘制、资源缺失/损坏降级且恢复后可重新加载，以及超长左文不会覆盖右侧周期。"""
    from PIL import ImageColor, ImageDraw

    from src.services.report import sections_renderer as sr
    from src.services.report.themes import THEME_DAILY

    period = resolve_report_period(REPORT_TYPE_DAILY, "Asia/Shanghai", now_utc=datetime(2026, 12, 27, 8, 0, tzinfo=UTC))
    data = GroupReportData(
        chat_id=-1001, chat_title="测试群", timezone_str="Asia/Shanghai", locale="zh-CN",
        period=period, total_messages=10, prev_total_messages=5, delta_pct=100.0,
        active_users=2, reply_count=2, reply_rate_pct=20.0, media_total=0,
        photo_count=0, sticker_count=0, voice_count=0, video_count=0, document_count=0,
        activity_buckets=(10,) + (0,) * 23, peak_bucket_index=0, peak_count=10, active_buckets=1,
        top_speakers=(), hot_words=(), highlights=ReportHighlights(),
    )

    real_path = sr._FOOTER_AVATAR_PATH
    bg_rgb = ImageColor.getrgb(THEME_DAILY.canvas_bg)
    solid_bg = bytes(bg_rgb) * (24 * 24)

    def _render_foot() -> Image.Image:
        img = Image.new("RGB", (320, 60), THEME_DAILY.canvas_bg)
        sr.draw_footer(ImageDraw.Draw(img), data, THEME_DAILY, width=320, y=10, margin=20, canvas=img)
        return img

    monkeypatch.setattr(sr, "_FOOTER_AVATAR_CACHE", {})
    monkeypatch.setattr(sr, "_FOOTER_AVATAR_LAST_ERROR", None)

    # 1. 正常资源：左侧头像区域存在非背景像素
    rendered_ok = _render_foot()
    assert rendered_ok.crop((20, 14, 44, 38)).tobytes() != solid_bg

    # 2. 资源缺失：优雅降级不抛异常，左侧不绘头像，且不永久缓存 None
    monkeypatch.setattr(sr, "_FOOTER_AVATAR_PATH", tmp_path / "missing.png")
    rendered_missing = _render_foot()
    assert rendered_missing.crop((20, 14, 44, 38)).tobytes() != rendered_ok.crop((20, 14, 44, 38)).tobytes()

    # 3. 资源损坏：同样降级不抛异常
    corrupt_path = tmp_path / "corrupt.png"
    corrupt_path.write_bytes(b"not a valid png")
    monkeypatch.setattr(sr, "_FOOTER_AVATAR_PATH", corrupt_path)
    rendered_corrupt = _render_foot()
    assert rendered_corrupt.crop((20, 14, 44, 38)).tobytes() != rendered_ok.crop((20, 14, 44, 38)).tobytes()

    # 4. 资源恢复：立即恢复绘制头像
    monkeypatch.setattr(sr, "_FOOTER_AVATAR_PATH", real_path)
    rendered_recovered = _render_foot()
    assert rendered_recovered.crop((20, 14, 44, 38)).tobytes() != solid_bg

    # 5. 超长左侧文案截断，不破坏右侧周期绘制区域
    long_text = "这是一段非常非常长的测试页脚文案" * 6
    captured: list[str] = []
    orig_t = sr.t

    def _fake_t(key, locale, **kwargs):
        if key == "report.card.footer_left":
            return long_text
        return orig_t(key, locale, **kwargs)

    monkeypatch.setattr(sr, "t", _fake_t)
    orig_truncate = sr.truncate_to_width

    def _spy_truncate(text, font, max_width):
        res = orig_truncate(text, font, max_width)
        captured.append(res)
        return res

    monkeypatch.setattr(sr, "truncate_to_width", _spy_truncate)
    _render_foot()
    assert captured and captured[0].endswith("…") and len(captured[0]) < len(long_text)

