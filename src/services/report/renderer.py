"""群聊零成本定期报告高清 PNG 卡片总装渲染器与配文/降级文本构建器。"""

from __future__ import annotations

import html
import io
import threading

from PIL import Image, ImageDraw

from src.bot.utils.sender import resolve_telegram_message_links
from src.i18n import t
from src.services.report.chart_renderer import (
    draw_activity_chart,
    draw_header_banner,
    draw_kpi_strip,
    format_peak_label,
)
from src.services.report.sections_renderer import (
    draw_footer,
    draw_highlights_section,
    draw_keywords_and_media_card,
    draw_speakers_card,
)
from src.services.report.themes import get_report_theme
from src.services.report.types import GroupReportData, RenderedReportCard

# 手机端 9:16–9:18 竖版长海报宽度（高 DPI 清晰度 + 单手浏览高可读性）
CARD_WIDTH = 840
CARD_MARGIN = 34
_CANVAS_MAX_HEIGHT = 2200
_CAPTION_TITLE_MAX_LEN = 80
_CAPTION_NAME_MAX_LEN = 48

# 串行化 Pillow/FreeType 绘图：规避全局缓存 FreeTypeFont 的 FT_Face 多线程竞态并封顶峰值内存
_RENDER_LOCK = threading.Lock()


def _clip_caption_field(value: str, max_len: int) -> str:
    text = (value or "").strip()
    if len(text) <= max_len:
        return text
    return text[: max_len - 1].rstrip() + "…"


def _build_hot_topic_link_line(
    data: GroupReportData,
    *,
    chat_username: str | None = None,
) -> str:
    """为配文构造可点击的最热话题 Telegram 消息深链（静态卡片无法点击，图文互补）。"""
    hot = data.highlights.most_replied
    if hot is None:
        return ""
    raw_link = resolve_telegram_message_links(
        f"(msg:{hot.message_id})",
        chat_id=data.chat_id,
        chat_username=chat_username,
    )
    href = raw_link.strip("()")
    if not href.startswith("https://"):
        return ""
    return "\n" + t(
        "report.caption.hot_topic_link",
        data.locale,
        author=html.escape(_clip_caption_field(hot.display_name, _CAPTION_NAME_MAX_LEN)),
        count=hot.reply_count,
        href=html.escape(href, quote=True),
    )


def build_report_caption_html(
    data: GroupReportData,
    *,
    chat_username: str | None = None,
) -> str:
    """构建附在 PNG 卡片下方的精炼 Telegram HTML 配文（提前限长确保不触发 1024 截断破标签）。"""
    title_label = t(f"report.name.{data.period.report_type}", data.locale)
    delta_str = ""
    if data.delta_pct is not None:
        sign = "+" if data.delta_pct > 0 else ""
        delta_str = f" ({sign}{data.delta_pct:.1f}%)"
    top_line = ""
    if data.top_speakers:
        top = data.top_speakers[0]
        top_line = "\n" + t(
            "report.caption.top_speaker",
            data.locale,
            name=html.escape(_clip_caption_field(top.display_name, _CAPTION_NAME_MAX_LEN)),
            count=f"{top.count:,}",
        )
    hot_line = _build_hot_topic_link_line(data, chat_username=chat_username)
    return (
        t(
            "report.caption.body",
            data.locale,
            report_name=html.escape(title_label),
            chat_title=html.escape(_clip_caption_field(data.chat_title, _CAPTION_TITLE_MAX_LEN)),
            date_range=html.escape(data.period.date_range_label),
            messages=f"{data.total_messages:,}",
            delta=delta_str,
            members=f"{data.active_users:,}",
            peak=html.escape(format_peak_label(data)),
        )
        + top_line
        + hot_line
    )


def build_report_fallback_html(
    data: GroupReportData,
    *,
    chat_username: str | None = None,
) -> str:
    """当图片渲染或上传失败时的全文本 HTML 降级版本，确保零点推送必达。"""
    lines = [build_report_caption_html(data, chat_username=chat_username)]
    if data.top_speakers:
        ranking = ", ".join(
            f"{idx + 1}. {html.escape(s.display_name)} ({s.count})"
            for idx, s in enumerate(data.top_speakers)
        )
        lines.append(t("report.fallback.speakers", data.locale, ranking=ranking))
    if data.hot_words:
        words = " · ".join(html.escape(w.word) for w in data.hot_words[:6])
        lines.append(t("report.fallback.keywords", data.locale, words=words))
    return "\n".join(lines)


def render_report_png(data: GroupReportData) -> bytes:
    """使用 Pillow 线程安全地渲染竖版 Bento 统计卡片并编码为优化后的 PNG 字节流。"""
    theme = get_report_theme(data.period.report_type)
    with _RENDER_LOCK:
        img = Image.new("RGB", (CARD_WIDTH, _CANVAS_MAX_HEIGHT), color=theme.canvas_bg)
        draw = ImageDraw.Draw(img)
        content_w = CARD_WIDTH - CARD_MARGIN * 2

        cur_y = draw_header_banner(draw, data, theme, width=CARD_WIDTH, margin=CARD_MARGIN)
        cur_y = draw_kpi_strip(draw, data, theme, x=CARD_MARGIN, y=cur_y, content_w=content_w)
        cur_y = draw_activity_chart(draw, data, theme, x=CARD_MARGIN, y=cur_y, content_w=content_w)
        cur_y = draw_speakers_card(draw, data, theme, x=CARD_MARGIN, y=cur_y, content_w=content_w)
        cur_y = draw_keywords_and_media_card(
            draw, data, theme, x=CARD_MARGIN, y=cur_y, content_w=content_w
        )
        cur_y = draw_highlights_section(draw, data, theme, x=CARD_MARGIN, y=cur_y, content_w=content_w)
        final_y = draw_footer(
            draw, data, theme, width=CARD_WIDTH, y=cur_y, margin=CARD_MARGIN, canvas=img
        )

        crop_h = min(_CANVAS_MAX_HEIGHT, final_y + 24)
        cropped = img.crop((0, 0, CARD_WIDTH, crop_h))
        buf = io.BytesIO()
        cropped.save(buf, format="PNG", optimize=True)
        return buf.getvalue()


def render_report_card(
    data: GroupReportData,
    *,
    chat_username: str | None = None,
) -> RenderedReportCard:
    """生成完整的 PNG 卡片图像、HTML 配文与降级纯文本摘要。"""
    png_bytes = render_report_png(data)
    filename = f"chimey_{data.period.report_type}_{data.period.period_key}.png"
    return RenderedReportCard(
        png_bytes=png_bytes,
        filename=filename,
        caption_html=build_report_caption_html(data, chat_username=chat_username),
        fallback_html=build_report_fallback_html(data, chat_username=chat_username),
    )
