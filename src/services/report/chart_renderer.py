"""卡片上半区渲染器（手机端竖版优化）：头图横幅、2×2 Bento KPI 网格与时段柱状分布图。"""

from __future__ import annotations

from PIL import ImageDraw

from src.i18n import t
from src.services.report.constants import (
    REPORT_TYPE_DAILY,
    REPORT_TYPE_WEEKLY,
)
from src.services.report.fonts import (
    load_font,
    measure_text_width,
    sanitize_card_text,
    truncate_to_width,
)
from src.services.report.themes import ReportTheme, draw_card, draw_pill, draw_section_header
from src.services.report.types import GroupReportData

_WEEKDAY_LABELS_ZH = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
_WEEKDAY_LABELS_EN = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def format_peak_label(data: GroupReportData) -> str:
    """将峰值桶下标格式化为人类可读的时段标签（22:00 / 周三 / 18日）。"""
    if data.peak_count <= 0:
        return "--"
    idx = data.peak_bucket_index
    kind = data.period.bucket_kind
    if kind == "hour":
        return f"{idx:02d}:00"
    if kind == "isodow":
        labels = _WEEKDAY_LABELS_ZH if data.locale.startswith("zh") else _WEEKDAY_LABELS_EN
        return labels[idx] if 0 <= idx < len(labels) else f"D{idx + 1}"
    day_num = idx + 1
    return f"{day_num}日" if data.locale.startswith("zh") else f"Day {day_num}"


def _format_delta_badge(data: GroupReportData) -> tuple[str, bool | None]:
    """返回 (展示文本, 是否增长/下降/无对比)。"""
    if data.delta_pct is None:
        return (
            (t("report.card.delta_new", data.locale), None)
            if data.total_messages > 0
            else ("--", None)
        )
    if abs(data.delta_pct) < 0.1:
        return "0.0%", None
    sign = "+" if data.delta_pct > 0 else ""
    return f"{sign}{data.delta_pct:.1f}%", data.delta_pct > 0


def draw_header_banner(
    draw: ImageDraw.ImageDraw,
    data: GroupReportData,
    theme: ReportTheme,
    *,
    width: int,
    margin: int,
) -> int:
    """绘制顶部主题色条、报告类型胶囊、群名称与周期时间标签。"""
    draw.rectangle((0, 0, width, 10), fill=theme.accent_primary)

    badge_key = f"report.card.badge.{data.period.report_type}"
    badge_text = t(badge_key, data.locale)
    y = 32
    badge_font = load_font(16, bold=True)
    badge_w, badge_h = draw_pill(
        draw,
        margin,
        y,
        badge_text,
        badge_font,
        bg=theme.accent_primary,
        fg=theme.accent_on_primary,
        pad_x=16,
        pad_y=7,
    )

    date_font = load_font(16, bold=False)
    date_label = f"{data.period.date_range_label} · {data.timezone_str}"
    draw.text(
        (margin + badge_w + 14, y + max(0, (badge_h - 19) // 2)),
        truncate_to_width(date_label, date_font, width - margin * 2 - badge_w - 18),
        font=date_font,
        fill=theme.ink_muted,
    )

    title_y = y + badge_h + 16
    title_font = load_font(34, bold=True)
    safe_title = sanitize_card_text(data.chat_title, fallback=f"Group {data.chat_id}")
    clipped_title = truncate_to_width(safe_title, title_font, width - margin * 2)
    draw.text((margin, title_y), clipped_title, font=title_font, fill=theme.ink_primary)

    return title_y + 56


def _draw_single_kpi(
    draw: ImageDraw.ImageDraw,
    box: tuple[int, int, int, int],
    theme: ReportTheme,
    *,
    label: str,
    value: str,
    subtext: str,
    badge: tuple[str, str, str] | None = None,
) -> None:
    draw_card(draw, box, theme, radius=18)
    x0, y0, x1, _ = box
    inner_w = x1 - x0 - 40
    label_font = load_font(16, bold=False)
    val_font = load_font(36, bold=True)
    sub_font = load_font(15, bold=False)

    draw.text(
        (x0 + 20, y0 + 16),
        truncate_to_width(label, label_font, inner_w),
        font=label_font,
        fill=theme.ink_muted,
    )
    val_str = truncate_to_width(value, val_font, inner_w)
    draw.text((x0 + 20, y0 + 44), val_str, font=val_font, fill=theme.ink_primary)

    if badge is not None:
        b_text, b_bg, b_fg = badge
        b_font = load_font(14, bold=True)
        val_w = int(round(measure_text_width(val_str, val_font)))
        bx = x0 + 20 + val_w + 12
        if bx + int(measure_text_width(b_text, b_font)) + 24 <= x1 - 14:
            draw_pill(draw, bx, y0 + 54, b_text, b_font, bg=b_bg, fg=b_fg, pad_x=11, pad_y=4)

    draw.text(
        (x0 + 20, y0 + 96),
        truncate_to_width(subtext, sub_font, inner_w),
        font=sub_font,
        fill=theme.ink_secondary,
    )


def draw_kpi_strip(
    draw: ImageDraw.ImageDraw,
    data: GroupReportData,
    theme: ReportTheme,
    *,
    x: int,
    y: int,
    content_w: int,
) -> int:
    """绘制 2×2 手机端宽格 KPI 网格（消息量、活跃人数、峰值时段、回复率与媒体）。"""
    gap_x = 16
    gap_y = 14
    card_w = (content_w - gap_x) // 2
    card_h = 130

    delta_text, is_up = _format_delta_badge(data)
    if is_up is True:
        delta_badge = (delta_text, theme.delta_up_bg, theme.delta_up_fg)
    elif is_up is False:
        delta_badge = (delta_text, theme.delta_down_bg, theme.delta_down_fg)
    else:
        delta_badge = (delta_text, theme.subtle_bg, theme.ink_muted)

    prev_key = (
        "report.card.kpi_prev_live"
        if data.period.period_key.endswith("-live")
        else "report.card.kpi_prev"
    )
    avg_per_user = round(data.total_messages / data.active_users, 1) if data.active_users > 0 else 0.0
    items = [
        (
            t("report.card.kpi_messages", data.locale),
            f"{data.total_messages:,}",
            t(prev_key, data.locale, count=f"{data.prev_total_messages:,}"),
            delta_badge,
        ),
        (
            t("report.card.kpi_members", data.locale),
            f"{data.active_users:,}",
            t("report.card.kpi_avg_user", data.locale, avg=f"{avg_per_user:.1f}"),
            None,
        ),
        (
            t("report.card.kpi_peak", data.locale),
            format_peak_label(data),
            t("report.card.kpi_peak_msgs", data.locale, count=f"{data.peak_count:,}"),
            None,
        ),
        (
            t("report.card.kpi_reply_rate", data.locale),
            f"{data.reply_rate_pct:.0f}%",
            t("report.card.kpi_media_count", data.locale, count=f"{data.media_total:,}"),
            None,
        ),
    ]
    for idx, (label, value, subtext, badge) in enumerate(items):
        row, col = divmod(idx, 2)
        cx = x + col * (card_w + gap_x)
        cy = y + row * (card_h + gap_y)
        _draw_single_kpi(
            draw,
            (cx, cy, cx + card_w, cy + card_h),
            theme,
            label=label,
            value=value,
            subtext=subtext,
            badge=badge,
        )
    return y + card_h * 2 + gap_y + 18


def _build_axis_labels(data: GroupReportData) -> list[tuple[int, str]]:
    """按柱状图桶类型生成稀疏清爽的 X 轴刻度。"""
    n = len(data.activity_buckets)
    kind = data.period.bucket_kind
    if kind == "hour":
        return [(h, f"{h:02d}") for h in (0, 4, 8, 12, 16, 20, 23) if h < n]
    if kind == "isodow":
        labels = _WEEKDAY_LABELS_ZH if data.locale.startswith("zh") else _WEEKDAY_LABELS_EN
        return [(i, labels[i]) for i in range(min(n, len(labels)))]
    ticks = [0, 4, 9, 14, 19, 24, n - 1]
    seen: list[tuple[int, str]] = []
    for idx in ticks:
        if 0 <= idx < n and all(existing[0] != idx for existing in seen):
            seen.append((idx, str(idx + 1)))
    return seen


def _chart_subtitle(data: GroupReportData) -> str:
    if data.period.report_type == REPORT_TYPE_DAILY:
        return t("report.card.chart_sub_daily", data.locale, active=data.active_buckets)
    if data.period.report_type == REPORT_TYPE_WEEKLY:
        return t("report.card.chart_sub_weekly", data.locale, active=data.active_buckets)
    return t(
        "report.card.chart_sub_monthly",
        data.locale,
        active=data.active_buckets,
        total=data.period.bucket_count,
    )


def draw_activity_chart(
    draw: ImageDraw.ImageDraw,
    data: GroupReportData,
    theme: ReportTheme,
    *,
    x: int,
    y: int,
    content_w: int,
) -> int:
    """绘制高质感圆角柱状分布图（自动高亮峰值并标注数字）。"""
    card_h = 236
    draw_card(draw, (x, y, x + content_w, y + card_h), theme, radius=20)
    pad = 24
    chart_top = draw_section_header(
        draw,
        x + pad,
        y + 18,
        content_w - pad * 2,
        t("report.card.sec_activity", data.locale),
        theme,
        subtitle=_chart_subtitle(data),
    )

    plot_x0 = x + pad + 4
    plot_x1 = x + content_w - pad - 4
    plot_y0 = chart_top + 16
    plot_y1 = y + card_h - 42
    plot_h = max(60, plot_y1 - plot_y0)

    for ratio in (0.0, 0.5, 1.0):
        gy = int(plot_y1 - plot_h * ratio)
        draw.line((plot_x0, gy, plot_x1, gy), fill=theme.grid_line, width=1)

    buckets = data.activity_buckets
    n = len(buckets)
    max_val = max(buckets) if buckets else 0
    if n == 0:
        return y + card_h + 18

    total_w = plot_x1 - plot_x0
    step = total_w / n
    gap = max(3, min(16, int(step * 0.28)))
    bar_w = max(6, int(step - gap))
    peak_font = load_font(14, bold=True)

    for idx, val in enumerate(buckets):
        bx0 = int(plot_x0 + idx * step + (step - bar_w) / 2)
        bx1 = bx0 + bar_w
        if max_val > 0 and val > 0:
            bh = max(6, int(round((val / max_val) * plot_h)))
            is_peak = idx == data.peak_bucket_index
            fill = theme.bar_peak if is_peak else theme.bar_normal
            draw.rounded_rectangle(
                (bx0, plot_y1 - bh, bx1, plot_y1),
                radius=min(6, bar_w // 2),
                fill=fill,
            )
            if is_peak:
                lbl = str(val)
                lw = int(round(measure_text_width(lbl, peak_font)))
                cx = (bx0 + bx1) // 2
                lbl_x = max(plot_x0, min(plot_x1 - lw, cx - lw // 2))
                draw.text(
                    (lbl_x, plot_y1 - bh - 20),
                    lbl,
                    font=peak_font,
                    fill=theme.accent_primary,
                )
        else:
            draw.rounded_rectangle((bx0, plot_y1 - 3, bx1, plot_y1), radius=1, fill=theme.bar_track)

    tick_font = load_font(14, bold=False)
    for idx, label in _build_axis_labels(data):
        cx = int(plot_x0 + (idx + 0.5) * step)
        tw = int(round(measure_text_width(label, tick_font)))
        draw.text((cx - tw // 2, plot_y1 + 10), label, font=tick_font, fill=theme.ink_muted)

    return y + card_h + 18
