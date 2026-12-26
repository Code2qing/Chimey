"""日报 / 周报 / 月报卡片视觉主题色板与基础矢量绘制原语。"""

from __future__ import annotations

from dataclasses import dataclass

from PIL import ImageDraw

from src.services.report.constants import (
    REPORT_TYPE_DAILY,
    REPORT_TYPE_MONTHLY,
    REPORT_TYPE_TODAY,
    REPORT_TYPE_WEEKLY,
)
from src.services.report.fonts import FontType, load_font, measure_text_width


@dataclass(frozen=True, slots=True)
class ReportTheme:
    """杂志 Bento 卡片视觉色板。"""

    canvas_bg: str
    card_bg: str
    card_border: str
    subtle_bg: str
    ink_primary: str
    ink_secondary: str
    ink_muted: str
    accent_primary: str
    accent_soft: str
    accent_on_primary: str
    accent_secondary: str
    accent_secondary_soft: str
    bar_track: str
    bar_normal: str
    bar_peak: str
    grid_line: str
    delta_up_bg: str
    delta_up_fg: str
    delta_down_bg: str
    delta_down_fg: str
    medal_colors: tuple[str, str, str, str, str]


THEME_DAILY = ReportTheme(
    canvas_bg="#F8F5F0",
    card_bg="#FFFFFF",
    card_border="#E7E0D4",
    subtle_bg="#F3EEE6",
    ink_primary="#1C1917",
    ink_secondary="#44403C",
    ink_muted="#78716C",
    accent_primary="#D97706",
    accent_soft="#FEF3C7",
    accent_on_primary="#FFFFFF",
    accent_secondary="#0F766E",
    accent_secondary_soft="#CCFBF1",
    bar_track="#F1ECE3",
    bar_normal="#D9CFC0",
    bar_peak="#D97706",
    grid_line="#EFEAE0",
    delta_up_bg="#DCFCE7",
    delta_up_fg="#15803D",
    delta_down_bg="#FEE2E2",
    delta_down_fg="#B91C1C",
    medal_colors=("#D97706", "#64748B", "#B45309", "#0F766E", "#78716C"),
)

THEME_WEEKLY = ReportTheme(
    canvas_bg="#F1F5F9",
    card_bg="#FFFFFF",
    card_border="#DCE3EE",
    subtle_bg="#EEF2FA",
    ink_primary="#0F172A",
    ink_secondary="#334155",
    ink_muted="#64748B",
    accent_primary="#4F46E5",
    accent_soft="#E0E7FF",
    accent_on_primary="#FFFFFF",
    accent_secondary="#0284C7",
    accent_secondary_soft="#E0F2FE",
    bar_track="#E8EEF6",
    bar_normal="#C7D2FE",
    bar_peak="#4F46E5",
    grid_line="#E6ECF5",
    delta_up_bg="#DCFCE7",
    delta_up_fg="#15803D",
    delta_down_bg="#FFE4E6",
    delta_down_fg="#BE123C",
    medal_colors=("#4F46E5", "#0284C7", "#7C3AED", "#0F766E", "#64748B"),
)

THEME_MONTHLY = ReportTheme(
    canvas_bg="#0B1120",
    card_bg="#131C31",
    card_border="#24324E",
    subtle_bg="#1A2640",
    ink_primary="#F8FAFC",
    ink_secondary="#CBD5E1",
    ink_muted="#94A3B8",
    accent_primary="#F59E0B",
    accent_soft="#2D2414",
    accent_on_primary="#0B1120",
    accent_secondary="#38BDF8",
    accent_secondary_soft="#122A3E",
    bar_track="#1C2942",
    bar_normal="#32466B",
    bar_peak="#F59E0B",
    grid_line="#1E2C47",
    delta_up_bg="#0F2E24",
    delta_up_fg="#34D399",
    delta_down_bg="#331521",
    delta_down_fg="#FB7185",
    medal_colors=("#F59E0B", "#38BDF8", "#A78BFA", "#34D399", "#94A3B8"),
)

_THEME_BY_TYPE: dict[str, ReportTheme] = {
    REPORT_TYPE_DAILY: THEME_DAILY,
    REPORT_TYPE_TODAY: THEME_DAILY,
    REPORT_TYPE_WEEKLY: THEME_WEEKLY,
    REPORT_TYPE_MONTHLY: THEME_MONTHLY,
}


def get_report_theme(report_type: str) -> ReportTheme:
    return _THEME_BY_TYPE.get(report_type, THEME_DAILY)


def draw_card(
    draw: ImageDraw.ImageDraw,
    box: tuple[int, int, int, int],
    theme: ReportTheme,
    *,
    radius: int = 20,
    fill: str | None = None,
    outline: str | None = None,
) -> None:
    """绘制带细描边的圆角 Bento 容器卡片。"""
    draw.rounded_rectangle(
        box,
        radius=radius,
        fill=fill or theme.card_bg,
        outline=outline or theme.card_border,
        width=2,
    )


def draw_pill(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    text: str,
    font: FontType,
    *,
    bg: str,
    fg: str,
    border: str | None = None,
    pad_x: int = 16,
    pad_y: int = 8,
    radius: int = 999,
) -> tuple[int, int]:
    """绘制圆角胶囊标签并返回其像素尺寸 (width, height)，采用中线锚点精准居中。"""
    text_w = int(round(measure_text_width(text, font)))
    ref_bbox = font.getbbox("Ag中")
    line_h = max(14, int(ref_bbox[3] - ref_bbox[1]))
    w = text_w + pad_x * 2
    h = line_h + pad_y * 2
    draw.rounded_rectangle(
        (x, y, x + w, y + h),
        radius=min(radius, h // 2),
        fill=bg,
        outline=border,
        width=1 if border else 0,
    )
    try:
        draw.text((x + w / 2, y + h / 2), text, font=font, fill=fg, anchor="mm")
    except ValueError:
        draw.text((x + pad_x, y + pad_y), text, font=font, fill=fg)
    return w, h


def draw_section_header(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    width: int,
    title: str,
    theme: ReportTheme,
    *,
    subtitle: str = "",
    accent_color: str | None = None,
) -> int:
    """绘制带左侧色条的分区标题行，返回内容起始 Y 坐标。"""
    accent = accent_color or theme.accent_primary
    title_font = load_font(22, bold=True)
    sub_font = load_font(16, bold=False)

    draw.rounded_rectangle((x, y + 6, x + 6, y + 28), radius=3, fill=accent)
    draw.text((x + 16, y), title, font=title_font, fill=theme.ink_primary)
    if subtitle:
        sub_w = int(round(measure_text_width(subtitle, sub_font)))
        draw.text((x + width - sub_w, y + 6), subtitle, font=sub_font, fill=theme.ink_muted)
    return y + 42
