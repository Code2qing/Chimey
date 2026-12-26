"""群聊零成本定期报告（日报 / 周报 / 月报）服务包公共导出。"""

from src.services.report.aggregator import ReportAggregatorService, report_aggregator
from src.services.report.constants import (
    ALL_REPORT_TYPES,
    REPORT_TYPE_DAILY,
    REPORT_TYPE_MONTHLY,
    REPORT_TYPE_TODAY,
    REPORT_TYPE_WEEKLY,
    SCHEDULED_REPORT_TYPES,
)
from src.services.report.delivery import resolve_chat_username_safe, send_report_card
from src.services.report.period import evaluate_due_scheduled_reports, resolve_report_period
from src.services.report.renderer import render_report_card, render_report_png
from src.services.report.types import GroupReportData, RenderedReportCard, ReportPeriod

__all__ = [
    "ALL_REPORT_TYPES",
    "GroupReportData",
    "REPORT_TYPE_DAILY",
    "REPORT_TYPE_MONTHLY",
    "REPORT_TYPE_TODAY",
    "REPORT_TYPE_WEEKLY",
    "RenderedReportCard",
    "ReportAggregatorService",
    "ReportPeriod",
    "SCHEDULED_REPORT_TYPES",
    "evaluate_due_scheduled_reports",
    "render_report_card",
    "render_report_png",
    "report_aggregator",
    "resolve_chat_username_safe",
    "resolve_report_period",
    "send_report_card",
]
