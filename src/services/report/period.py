"""群时区感知的日报 / 周报 / 月报周期窗口与零点触发判定逻辑（纯函数）。"""

from __future__ import annotations

import calendar
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from src.services.report.constants import (
    MIDNIGHT_TRIGGER_WINDOW_SECONDS,
    REPORT_TYPE_DAILY,
    REPORT_TYPE_MONTHLY,
    REPORT_TYPE_WEEKLY,
)
from src.services.report.types import ReportPeriod
from src.utils.timezone import get_safe_zone_info


def _local_midnight(day: date, tz: ZoneInfo) -> datetime:
    """构造指定群本地时区某日 00:00:00 的带时区 datetime（规避夏令时偏移错误）。"""
    return datetime(day.year, day.month, day.day, 0, 0, 0, tzinfo=tz)


def _prev_month_year_month(year: int, month: int) -> tuple[int, int]:
    return (year - 1, 12) if month == 1 else (year, month - 1)


def _format_live_date_range(start_day: date, now_local: datetime) -> str:
    """格式化当前进行中周期的时间区间（中英文通用、跨年自动补全年份）。"""
    if start_day == now_local.date():
        return f"{start_day.strftime('%Y-%m-%d')} 00:00–{now_local.strftime('%H:%M')}"
    end_fmt = "%Y-%m-%d %H:%M" if start_day.year != now_local.year else "%m-%d %H:%M"
    return f"{start_day.strftime('%Y-%m-%d')} ~ {now_local.strftime(end_fmt)}"


def _live_prev_end_utc(
    start_local: datetime, prev_start_local: datetime, now_local: datetime
) -> datetime:
    """计算当前周期同比上周期的截止 UTC（按真实已流逝秒数对齐，且不越过上周期终点）。"""
    start_utc = start_local.astimezone(UTC)
    prev_start_utc = prev_start_local.astimezone(UTC)
    elapsed = max(timedelta(seconds=1), now_local.astimezone(UTC) - start_utc)
    return min(start_utc, prev_start_utc + elapsed)


def _build_daily_period(
    now_local: datetime, tz: ZoneInfo, *, current_period: bool = False
) -> ReportPeriod:
    today = now_local.date()
    if current_period:
        yesterday = today - timedelta(days=1)
        start_local = _local_midnight(today, tz)
        prev_start_local = _local_midnight(yesterday, tz)
        return ReportPeriod(
            report_type=REPORT_TYPE_DAILY,
            period_key=f"{today.isoformat()}-live",
            start_utc=start_local.astimezone(UTC),
            end_utc=now_local.astimezone(UTC),
            prev_start_utc=prev_start_local.astimezone(UTC),
            prev_end_utc=_live_prev_end_utc(start_local, prev_start_local, now_local),
            start_local=start_local,
            end_local_inclusive=now_local,
            date_range_label=_format_live_date_range(today, now_local),
            bucket_kind="hour",
            bucket_count=24,
        )
    yesterday = today - timedelta(days=1)
    prev_day = yesterday - timedelta(days=1)
    start_local = _local_midnight(yesterday, tz)
    end_local_excl = _local_midnight(today, tz)
    prev_start_local = _local_midnight(prev_day, tz)
    return ReportPeriod(
        report_type=REPORT_TYPE_DAILY,
        period_key=yesterday.isoformat(),
        start_utc=start_local.astimezone(UTC),
        end_utc=end_local_excl.astimezone(UTC),
        prev_start_utc=prev_start_local.astimezone(UTC),
        prev_end_utc=start_local.astimezone(UTC),
        start_local=start_local,
        end_local_inclusive=end_local_excl - timedelta(seconds=1),
        date_range_label=yesterday.strftime("%Y-%m-%d"),
        bucket_kind="hour",
        bucket_count=24,
    )


def _build_weekly_period(
    now_local: datetime, tz: ZoneInfo, *, current_period: bool = False
) -> ReportPeriod:
    today = now_local.date()
    this_monday = today - timedelta(days=today.weekday())
    last_monday = this_monday - timedelta(days=7)
    if current_period:
        iso_year, iso_week, _ = this_monday.isocalendar()
        start_local = _local_midnight(this_monday, tz)
        prev_start_local = _local_midnight(last_monday, tz)
        return ReportPeriod(
            report_type=REPORT_TYPE_WEEKLY,
            period_key=f"{iso_year}-W{iso_week:02d}-live",
            start_utc=start_local.astimezone(UTC),
            end_utc=now_local.astimezone(UTC),
            prev_start_utc=prev_start_local.astimezone(UTC),
            prev_end_utc=_live_prev_end_utc(start_local, prev_start_local, now_local),
            start_local=start_local,
            end_local_inclusive=now_local,
            date_range_label=_format_live_date_range(this_monday, now_local),
            bucket_kind="isodow",
            bucket_count=7,
        )
    prev_monday = last_monday - timedelta(days=7)
    last_sunday = this_monday - timedelta(days=1)
    iso_year, iso_week, _ = last_monday.isocalendar()
    start_local = _local_midnight(last_monday, tz)
    end_local_excl = _local_midnight(this_monday, tz)
    prev_start_local = _local_midnight(prev_monday, tz)
    end_fmt = "%Y-%m-%d" if last_monday.year != last_sunday.year else "%m-%d"
    return ReportPeriod(
        report_type=REPORT_TYPE_WEEKLY,
        period_key=f"{iso_year}-W{iso_week:02d}",
        start_utc=start_local.astimezone(UTC),
        end_utc=end_local_excl.astimezone(UTC),
        prev_start_utc=prev_start_local.astimezone(UTC),
        prev_end_utc=start_local.astimezone(UTC),
        start_local=start_local,
        end_local_inclusive=end_local_excl - timedelta(seconds=1),
        date_range_label=f"{last_monday.strftime('%Y-%m-%d')} ~ {last_sunday.strftime(end_fmt)}",
        bucket_kind="isodow",
        bucket_count=7,
    )


def _build_monthly_period(
    now_local: datetime, tz: ZoneInfo, *, current_period: bool = False
) -> ReportPeriod:
    today = now_local.date()
    this_month_first = date(today.year, today.month, 1)
    last_y, last_m = _prev_month_year_month(today.year, today.month)
    if current_period:
        days_in_this = calendar.monthrange(today.year, today.month)[1]
        start_local = _local_midnight(this_month_first, tz)
        prev_start_local = _local_midnight(date(last_y, last_m, 1), tz)
        return ReportPeriod(
            report_type=REPORT_TYPE_MONTHLY,
            period_key=f"{today.year:04d}-{today.month:02d}-live",
            start_utc=start_local.astimezone(UTC),
            end_utc=now_local.astimezone(UTC),
            prev_start_utc=prev_start_local.astimezone(UTC),
            prev_end_utc=_live_prev_end_utc(start_local, prev_start_local, now_local),
            start_local=start_local,
            end_local_inclusive=now_local,
            date_range_label=_format_live_date_range(this_month_first, now_local),
            bucket_kind="day",
            bucket_count=days_in_this,
        )
    prev_y, prev_m = _prev_month_year_month(last_y, last_m)
    days_in_target = calendar.monthrange(last_y, last_m)[1]
    start_local = _local_midnight(date(last_y, last_m, 1), tz)
    end_local_excl = _local_midnight(this_month_first, tz)
    prev_start_local = _local_midnight(date(prev_y, prev_m, 1), tz)
    return ReportPeriod(
        report_type=REPORT_TYPE_MONTHLY,
        period_key=f"{last_y:04d}-{last_m:02d}",
        start_utc=start_local.astimezone(UTC),
        end_utc=end_local_excl.astimezone(UTC),
        prev_start_utc=prev_start_local.astimezone(UTC),
        prev_end_utc=start_local.astimezone(UTC),
        start_local=start_local,
        end_local_inclusive=end_local_excl - timedelta(seconds=1),
        date_range_label=f"{last_y:04d}-{last_m:02d} ({days_in_target}d)",
        bucket_kind="day",
        bucket_count=days_in_target,
    )


def resolve_report_period(
    report_type: str,
    timezone_str: str,
    now_utc: datetime | None = None,
    *,
    current_period: bool = False,
) -> ReportPeriod:
    """按群本地时区解析指定报告类型的起止窗口与对比周期（current_period=True 时取当前进行中周期）。"""
    tz = get_safe_zone_info(timezone_str)
    ref_utc = now_utc or datetime.now(UTC)
    if ref_utc.tzinfo is None:
        ref_utc = ref_utc.replace(tzinfo=UTC)
    now_local = ref_utc.astimezone(tz)

    builders = {
        REPORT_TYPE_DAILY: _build_daily_period,
        REPORT_TYPE_WEEKLY: _build_weekly_period,
        REPORT_TYPE_MONTHLY: _build_monthly_period,
    }
    builder = builders.get(report_type)
    if builder is None:
        raise ValueError(f"Unsupported report_type: {report_type}")
    return builder(now_local, tz, current_period=current_period)


def evaluate_due_scheduled_reports(
    config: Any,
    timezone_str: str,
    now_utc: datetime | None = None,
) -> list[ReportPeriod]:
    """判定当前时刻（群本地零点起 1 小时窗口内，兼容夏令时零点跳时）有哪些已开启定期报告到期未发。"""
    tz = get_safe_zone_info(timezone_str)
    ref_utc = now_utc or datetime.now(UTC)
    if ref_utc.tzinfo is None:
        ref_utc = ref_utc.replace(tzinfo=UTC)
    now_local = ref_utc.astimezone(tz)

    day_start_utc = _local_midnight(now_local.date(), tz).astimezone(UTC)
    elapsed_since_midnight = (ref_utc - day_start_utc).total_seconds()
    if not (0 <= elapsed_since_midnight < MIDNIGHT_TRIGGER_WINDOW_SECONDS):
        return []

    due: list[ReportPeriod] = []
    if getattr(config, "daily_enabled", False):
        period = _build_daily_period(now_local, tz)
        if getattr(config, "last_daily_period", None) != period.period_key:
            due.append(period)

    if getattr(config, "weekly_enabled", False) and now_local.weekday() == 0:
        period = _build_weekly_period(now_local, tz)
        if getattr(config, "last_weekly_period", None) != period.period_key:
            due.append(period)

    if getattr(config, "monthly_enabled", False) and now_local.day == 1:
        period = _build_monthly_period(now_local, tz)
        if getattr(config, "last_monthly_period", None) != period.period_key:
            due.append(period)

    return due
