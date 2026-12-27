from datetime import UTC, datetime

from src.utils.timezone import (
    format_datetime_for_chat,
    parse_iso_with_chat_timezone,
)


def test_timezone_parse_and_format():
    """验证 naive/带偏移 ISO 时间换算为 UTC 以及 UTC 转群本地时区。"""
    parsed_naive = parse_iso_with_chat_timezone("2026-09-17T00:00:00", "Asia/Shanghai")
    assert parsed_naive == datetime(2026, 9, 16, 16, 0, 0, tzinfo=UTC)

    parsed_explicit = parse_iso_with_chat_timezone("2026-09-17T00:00:00+08:00", "UTC")
    assert parsed_explicit == datetime(2026, 9, 16, 16, 0, 0, tzinfo=UTC)

    utc_dt = datetime(2026, 9, 18, 12, 30, 0, tzinfo=UTC)
    assert format_datetime_for_chat(utc_dt, "Asia/Shanghai") == "2026-09-18 20:30:00"
    assert format_datetime_for_chat(utc_dt, "America/New_York") == "2026-09-18 08:30:00"
