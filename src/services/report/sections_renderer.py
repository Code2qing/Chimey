"""卡片中下半区渲染器（手机端全宽纵排 Bento）：话痨榜、热词云+媒体构成、趣味亮点与最热讨论。"""

from __future__ import annotations

import logging
from pathlib import Path

from PIL import Image, ImageDraw

from src.i18n import t
from src.services.report.fonts import (
    load_font,
    measure_text_width,
    sanitize_card_text,
    truncate_to_width,
    wrap_text_lines,
)
from src.services.report.themes import ReportTheme, draw_card, draw_pill, draw_section_header
from src.services.report.types import GroupReportData

logger = logging.getLogger("chimey.report.renderer")

_FOOTER_AVATAR_PATH = Path(__file__).resolve().parents[2] / "assets" / "chimey_avatar.png"
_FOOTER_AVATAR_SIZE = 24
_FOOTER_AVATAR_GAP = 8
_FOOTER_AVATAR_CACHE_MAX = 8
_FOOTER_AVATAR_CACHE: dict[tuple[int, str, int], Image.Image] = {}
_FOOTER_AVATAR_LAST_ERROR: str | None = None


def _load_footer_avatar(size: int, border_color: str) -> Image.Image | None:
    """加载内置圆形 Chimey 头像 PNG 并按主题描边缩放；不缓存失败结果，调用方禁止原地修改返回图像。"""
    global _FOOTER_AVATAR_LAST_ERROR
    if size <= 0:
        return None
    try:
        mtime_ns = _FOOTER_AVATAR_PATH.stat().st_mtime_ns
    except FileNotFoundError:
        err_key = f"missing:{_FOOTER_AVATAR_PATH}"
        if _FOOTER_AVATAR_LAST_ERROR != err_key:
            logger.warning("未找到页脚头像资源 %s，降级为纯文字页脚", _FOOTER_AVATAR_PATH)
            _FOOTER_AVATAR_LAST_ERROR = err_key
        return None
    except OSError as exc:
        err_key = f"stat:{exc}"
        if _FOOTER_AVATAR_LAST_ERROR != err_key:
            logger.warning("无法读取页脚头像资源 %s (%s)，降级为纯文字页脚", _FOOTER_AVATAR_PATH, exc)
            _FOOTER_AVATAR_LAST_ERROR = err_key
        return None

    cache_key = (size, border_color, mtime_ns)
    cached = _FOOTER_AVATAR_CACHE.get(cache_key)
    if cached is not None:
        _FOOTER_AVATAR_LAST_ERROR = None
        return cached

    try:
        with Image.open(_FOOTER_AVATAR_PATH) as raw:
            base = raw.convert("RGBA")
        w, h = base.size
        ImageDraw.Draw(base).ellipse(
            (1, 1, w - 2, h - 2), outline=border_color, width=max(1, round(w / size))
        )
        result = base.resize((size, size), Image.Resampling.LANCZOS)
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        err_key = f"decode:{mtime_ns}:{exc}"
        if _FOOTER_AVATAR_LAST_ERROR != err_key:
            logger.warning("页脚头像资源 %s 加载失败 (%s)，降级为纯文字页脚", _FOOTER_AVATAR_PATH, exc)
            _FOOTER_AVATAR_LAST_ERROR = err_key
        return None

    if len(_FOOTER_AVATAR_CACHE) >= _FOOTER_AVATAR_CACHE_MAX:
        _FOOTER_AVATAR_CACHE.pop(next(iter(_FOOTER_AVATAR_CACHE)))
    _FOOTER_AVATAR_CACHE[cache_key] = result
    _FOOTER_AVATAR_LAST_ERROR = None
    return result


def draw_speakers_card(
    draw: ImageDraw.ImageDraw,
    data: GroupReportData,
    theme: ReportTheme,
    *,
    x: int,
    y: int,
    content_w: int,
) -> int:
    """绘制全宽「活跃排行 Top 5」进度条排行榜卡片。"""
    pad = 24
    row_step = 56
    speaker_rows = len(data.top_speakers)
    card_h = (64 + max(1, speaker_rows) * row_step + 16) if speaker_rows else 124
    box = (x, y, x + content_w, y + card_h)
    draw_card(draw, box, theme, radius=20)

    inner_w = content_w - pad * 2
    cur_y = draw_section_header(
        draw,
        x + pad,
        y + 18,
        inner_w,
        t("report.card.sec_speakers", data.locale),
        theme,
        subtitle=t("report.card.sec_speakers_sub", data.locale),
    )

    if not data.top_speakers:
        empty_font = load_font(16, bold=False)
        draw.text(
            (x + pad, cur_y + 10),
            t("report.card.empty_section", data.locale),
            font=empty_font,
            fill=theme.ink_muted,
        )
        return y + card_h + 18

    max_cnt = max(s.count for s in data.top_speakers)
    name_font = load_font(18, bold=True)
    stat_font = load_font(16, bold=False)
    rank_font = load_font(15, bold=True)

    for idx, speaker in enumerate(data.top_speakers):
        row_y = cur_y + idx * row_step
        medal_color = theme.medal_colors[min(idx, len(theme.medal_colors) - 1)]

        cx, cy, r = x + pad + 14, row_y + 13, 14
        draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=medal_color)
        rank_txt = str(idx + 1)
        try:
            draw.text((cx, cy), rank_txt, font=rank_font, fill="#FFFFFF", anchor="mm")
        except ValueError:
            rw = int(round(measure_text_width(rank_txt, rank_font)))
            draw.text((cx - rw // 2, row_y + 4), rank_txt, font=rank_font, fill="#FFFFFF")

        stat_txt = f"{speaker.count:,}  ({speaker.share_pct:.0f}%)"
        stat_w = int(round(measure_text_width(stat_txt, stat_font)))
        draw.text(
            (x + content_w - pad - stat_w, row_y + 4),
            stat_txt,
            font=stat_font,
            fill=theme.ink_secondary,
        )

        name_x = x + pad + 40
        name_max_w = max(120, inner_w - 40 - stat_w - 16)
        safe_name = sanitize_card_text(speaker.display_name, fallback=f"User {speaker.user_id}")
        draw.text(
            (name_x, row_y + 2),
            truncate_to_width(safe_name, name_font, name_max_w),
            font=name_font,
            fill=theme.ink_primary,
        )

        bar_x0 = name_x
        bar_x1 = x + content_w - pad
        bar_y = row_y + 34
        bar_h = 10
        draw.rounded_rectangle((bar_x0, bar_y, bar_x1, bar_y + bar_h), radius=5, fill=theme.bar_track)
        fill_w = max(12, int(round((speaker.count / max_cnt) * (bar_x1 - bar_x0)))) if max_cnt > 0 else 0
        draw.rounded_rectangle((bar_x0, bar_y, bar_x0 + fill_w, bar_y + bar_h), radius=5, fill=medal_color)

    return y + card_h + 18


def _plan_keyword_pills(
    data: GroupReportData,
    max_width: int,
    *,
    max_rows: int = 3,
) -> list[list[tuple[int, str, int, int]]]:
    """预计算全宽热词胶囊换行排版，确保容器高度紧凑贴合无多余留白。"""
    rows: list[list[tuple[int, str, int, int]]] = []
    cur_row: list[tuple[int, str, int, int]] = []
    cur_x = 0

    for idx, kw in enumerate(data.hot_words):
        safe_word = sanitize_card_text(kw.word)
        if not safe_word:
            continue
        is_top = idx < 3
        font = load_font(18 if is_top else 16, bold=is_top)
        pill_txt = f"{safe_word}  {kw.count}"
        ref_bbox = font.getbbox("Ag中")
        pw = int(round(measure_text_width(pill_txt, font))) + 28
        ph = max(14, int(ref_bbox[3] - ref_bbox[1])) + 14

        if cur_row and cur_x + pw > max_width:
            rows.append(cur_row)
            if len(rows) >= max_rows:
                return rows
            cur_row = [(idx, pill_txt, pw, ph)]
            cur_x = pw + 10
        else:
            cur_row.append((idx, pill_txt, pw, ph))
            cur_x += pw + 10

    if cur_row and len(rows) < max_rows:
        rows.append(cur_row)
    return rows


def _build_media_summary_text(data: GroupReportData) -> str:
    parts = [
        (t("report.card.media_photo", data.locale), data.photo_count),
        (t("report.card.media_sticker", data.locale), data.sticker_count),
        (t("report.card.media_voice", data.locale), data.voice_count),
        (t("report.card.media_video", data.locale), data.video_count),
        (t("report.card.media_doc", data.locale), data.document_count),
    ]
    non_zero = [f"{lbl} {cnt}" for lbl, cnt in parts if cnt > 0]
    return " · ".join(non_zero) if non_zero else t("report.card.media_text_only", data.locale)


def draw_keywords_and_media_card(
    draw: ImageDraw.ImageDraw,
    data: GroupReportData,
    theme: ReportTheme,
    *,
    x: int,
    y: int,
    content_w: int,
) -> int:
    """绘制全宽「高频热词 + 媒体构成」自适应高度卡片。"""
    pad = 24
    inner_w = content_w - pad * 2
    pill_rows = _plan_keyword_pills(data, inner_w, max_rows=3)

    cloud_h = (
        sum(max(item[3] for item in row) for row in pill_rows) + max(0, len(pill_rows) - 1) * 12
        if pill_rows
        else 32
    )
    media_block_h = 54
    card_h = 62 + cloud_h + 22 + media_block_h + 18
    draw_card(draw, (x, y, x + content_w, y + card_h), theme, radius=20)

    cur_y = draw_section_header(
        draw,
        x + pad,
        y + 18,
        inner_w,
        t("report.card.sec_keywords", data.locale),
        theme,
        accent_color=theme.accent_secondary,
    )

    if not pill_rows:
        empty_font = load_font(16, bold=False)
        draw.text(
            (x + pad, cur_y + 4),
            t("report.card.empty_keywords", data.locale),
            font=empty_font,
            fill=theme.ink_muted,
        )
    else:
        row_y = cur_y + 2
        for row in pill_rows:
            row_x = x + pad
            row_h = 0
            for idx, pill_txt, _, _ in row:
                is_top = idx < 3
                font = load_font(18 if is_top else 16, bold=is_top)
                if idx == 0:
                    bg, fg, border = theme.accent_primary, theme.accent_on_primary, None
                elif idx < 3:
                    bg, fg, border = theme.accent_soft, theme.accent_primary, theme.accent_primary
                else:
                    bg, fg, border = theme.subtle_bg, theme.ink_secondary, theme.card_border
                pw, ph = draw_pill(
                    draw,
                    row_x,
                    row_y,
                    pill_txt,
                    font,
                    bg=bg,
                    fg=fg,
                    border=border,
                    pad_x=14,
                    pad_y=7,
                )
                row_x += pw + 10
                row_h = max(row_h, ph)
            row_y += row_h + 12

    media_y = y + card_h - media_block_h - 14
    draw.line((x + pad, media_y, x + content_w - pad, media_y), fill=theme.grid_line, width=1)
    lbl_font = load_font(15, bold=True)
    val_font = load_font(16, bold=False)
    media_label = t("report.card.media_mix", data.locale)
    lbl_w = int(round(measure_text_width(media_label, lbl_font)))
    draw.text((x + pad, media_y + 18), media_label, font=lbl_font, fill=theme.ink_muted)
    summary = _build_media_summary_text(data)
    draw.text(
        (x + pad + lbl_w + 18, media_y + 17),
        truncate_to_width(summary, val_font, inner_w - lbl_w - 18),
        font=val_font,
        fill=theme.ink_secondary,
    )
    return y + card_h + 18


def _collect_badge_entries(
    data: GroupReportData, theme: ReportTheme
) -> list[tuple[str, str, str, str]]:
    """整理需要展示的趣味称号列表: (称号标题, 获得者, 数值文本, 指示色)。"""
    hl = data.highlights
    entries: list[tuple[str, str, str, str]] = []
    if hl.night_owl:
        entries.append((
            t("report.card.badge_night_owl", data.locale),
            sanitize_card_text(hl.night_owl.display_name, fallback=f"User {hl.night_owl.user_id}"),
            t("report.card.badge_msgs_unit", data.locale, count=hl.night_owl.count),
            theme.medal_colors[2],
        ))
    if hl.early_bird:
        entries.append((
            t("report.card.badge_early_bird", data.locale),
            sanitize_card_text(hl.early_bird.display_name, fallback=f"User {hl.early_bird.user_id}"),
            t("report.card.badge_msgs_unit", data.locale, count=hl.early_bird.count),
            theme.accent_primary,
        ))
    if hl.top_pair:
        name_a = sanitize_card_text(hl.top_pair.user_a_name, fallback=f"U{hl.top_pair.user_a_id}")
        name_b = sanitize_card_text(hl.top_pair.user_b_name, fallback=f"U{hl.top_pair.user_b_id}")
        entries.append((
            t("report.card.badge_top_pair", data.locale),
            f"{name_a} & {name_b}",
            t("report.card.badge_replies_unit", data.locale, count=hl.top_pair.count),
            theme.accent_secondary,
        ))
    elif hl.media_sharer:
        entries.append((
            t("report.card.badge_media_sharer", data.locale),
            sanitize_card_text(hl.media_sharer.display_name, fallback=f"User {hl.media_sharer.user_id}"),
            t("report.card.badge_media_unit", data.locale, count=hl.media_sharer.count),
            theme.accent_secondary,
        ))
    return entries[:3]


def _draw_badge_rows(
    draw: ImageDraw.ImageDraw,
    badges: list[tuple[str, str, str, str]],
    theme: ReportTheme,
    *,
    x: int,
    y: int,
    inner_w: int,
    row_h: int,
    row_gap: int,
) -> None:
    """绘制手机端高可读横向称号行：[色点 + 称号] · [获得者] · [右侧统计]。"""
    title_font = load_font(15, bold=True)
    winner_font = load_font(18, bold=True)
    stat_font = load_font(15, bold=False)

    rendered_titles = [truncate_to_width(b[0], title_font, 210) for b in badges]
    aligned_title_w = max(
        (int(round(measure_text_width(ts, title_font))) for ts in rendered_titles),
        default=0,
    )
    winner_x = x + 36 + aligned_title_w + 20

    for idx, (title_str, (_, winner, count_txt, dot_color)) in enumerate(
        zip(rendered_titles, badges, strict=True)
    ):
        ry = y + idx * (row_h + row_gap)
        draw.rounded_rectangle((x, ry, x + inner_w, ry + row_h), radius=14, fill=theme.subtle_bg)
        cy = ry + row_h // 2
        draw.ellipse((x + 16, cy - 5, x + 26, cy + 5), fill=dot_color)
        stat_w = int(round(measure_text_width(count_txt, stat_font)))
        stat_x = x + inner_w - 18 - stat_w
        winner_max_w = max(80, stat_x - winner_x - 16)
        winner_str = truncate_to_width(winner, winner_font, winner_max_w)
        try:
            draw.text((x + 36, cy), title_str, font=title_font, fill=theme.ink_muted, anchor="lm")
            draw.text((winner_x, cy), winner_str, font=winner_font, fill=theme.ink_primary, anchor="lm")
            draw.text((stat_x, cy), count_txt, font=stat_font, fill=theme.ink_secondary, anchor="lm")
        except ValueError:
            draw.text((x + 36, ry + 17), title_str, font=title_font, fill=theme.ink_muted)
            draw.text((winner_x, ry + 15), winner_str, font=winner_font, fill=theme.ink_primary)
            draw.text((stat_x, ry + 17), count_txt, font=stat_font, fill=theme.ink_secondary)


def _draw_most_replied_box(
    draw: ImageDraw.ImageDraw,
    data: GroupReportData,
    theme: ReportTheme,
    *,
    most_replied,
    lines: list[str],
    quote_font,
    box: tuple[int, int, int, int],
) -> None:
    """绘制最热被回复消息引用高亮框。"""
    qx0, qy0, qx1, qy1 = box
    draw.rounded_rectangle(box, radius=14, fill=theme.subtle_bg)
    draw.rounded_rectangle(
        (qx0 + 12, qy0 + 14, qx0 + 17, qy1 - 14), radius=3, fill=theme.accent_primary
    )
    meta_font = load_font(15, bold=True)
    author = sanitize_card_text(most_replied.display_name, fallback=f"User {most_replied.user_id}")
    meta_txt = t(
        "report.card.hot_topic_meta",
        data.locale,
        author=author,
        count=most_replied.reply_count,
    )
    draw.text(
        (qx0 + 28, qy0 + 14),
        truncate_to_width(meta_txt, meta_font, qx1 - qx0 - 44),
        font=meta_font,
        fill=theme.accent_primary,
    )
    for line_idx, line in enumerate(lines):
        draw.text((qx0 + 28, qy0 + 44 + line_idx * 27), line, font=quote_font, fill=theme.ink_primary)


def draw_highlights_section(
    draw: ImageDraw.ImageDraw,
    data: GroupReportData,
    theme: ReportTheme,
    *,
    x: int,
    y: int,
    content_w: int,
) -> int:
    """绘制底部趣味称号与最热被回复话题卡片（无亮点时自动折叠节省空间）。"""
    badges = _collect_badge_entries(data, theme)
    most_replied = data.highlights.most_replied
    if not badges and most_replied is None:
        return y

    pad = 24
    inner_w = content_w - pad * 2
    quote_font = load_font(17, bold=False)
    quote_lines: list[str] = []
    if most_replied is not None:
        excerpt = sanitize_card_text(most_replied.text, fallback="...")
        quote_lines = wrap_text_lines(excerpt, quote_font, inner_w - 48, max_lines=2)

    row_h, row_gap = 52, 10
    badges_h = (len(badges) * row_h + max(0, len(badges) - 1) * row_gap) if badges else 0
    quote_h = (58 + max(1, len(quote_lines)) * 27) if most_replied is not None else 0
    gap_between = 14 if (badges and most_replied is not None) else 0
    card_h = 64 + badges_h + gap_between + quote_h + 20

    draw_card(draw, (x, y, x + content_w, y + card_h), theme, radius=20)
    cur_y = draw_section_header(
        draw,
        x + pad,
        y + 18,
        inner_w,
        t("report.card.sec_highlights", data.locale),
        theme,
    )

    if badges:
        _draw_badge_rows(
            draw,
            badges,
            theme,
            x=x + pad,
            y=cur_y,
            inner_w=inner_w,
            row_h=row_h,
            row_gap=row_gap,
        )
        cur_y += badges_h + gap_between

    if most_replied is not None:
        _draw_most_replied_box(
            draw,
            data,
            theme,
            most_replied=most_replied,
            lines=quote_lines,
            quote_font=quote_font,
            box=(x + pad, cur_y, x + content_w - pad, cur_y + quote_h),
        )

    return y + card_h + 18


def draw_footer(
    draw: ImageDraw.ImageDraw,
    data: GroupReportData,
    theme: ReportTheme,
    *,
    width: int,
    y: int,
    margin: int,
    canvas: Image.Image | None = None,
) -> int:
    """绘制底部轻量品牌注脚（迷你圆形头像 + 结语）与周期编码。"""
    foot_font = load_font(15, bold=False)
    left_txt = t("report.card.footer_left", data.locale)
    right_txt = t("report.card.footer_right", data.locale, period_key=data.period.period_key)

    cy = y + 16
    left_x = margin
    if canvas is not None:
        avatar = _load_footer_avatar(_FOOTER_AVATAR_SIZE, theme.card_border)
        if avatar is not None:
            canvas.paste(avatar, (margin, cy - _FOOTER_AVATAR_SIZE // 2), avatar)
            left_x = margin + _FOOTER_AVATAR_SIZE + _FOOTER_AVATAR_GAP

    rw = int(round(measure_text_width(right_txt, foot_font)))
    max_left_w = max(0, width - margin - rw - left_x - 16)
    left_txt = truncate_to_width(left_txt, foot_font, max_left_w)
    try:
        draw.text((left_x, cy), left_txt, font=foot_font, fill=theme.ink_muted, anchor="lm")
        draw.text((width - margin - rw, cy), right_txt, font=foot_font, fill=theme.ink_muted, anchor="lm")
    except ValueError:
        draw.text((left_x, y + 6), left_txt, font=foot_font, fill=theme.ink_muted)
        draw.text((width - margin - rw, y + 6), right_txt, font=foot_font, fill=theme.ink_muted)
    return y + 36
