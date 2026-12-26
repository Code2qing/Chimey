"""超管控制台：单群定时报告卡片子面板的文案渲染与内联键盘构建。"""

from __future__ import annotations

import html
from typing import Any

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from src.db.report_models import DEFAULT_REPORT_MIN_MESSAGES, ChatReportConfig
from src.i18n import t


def _bool_attr(cfg: Any, name: str) -> bool:
    return bool(isinstance(cfg, ChatReportConfig) and getattr(cfg, name, False))


def _int_min_messages(cfg: Any) -> int:
    if not isinstance(cfg, ChatReportConfig):
        return DEFAULT_REPORT_MIN_MESSAGES
    val = getattr(cfg, "min_messages", DEFAULT_REPORT_MIN_MESSAGES)
    return int(val) if isinstance(val, int) and not isinstance(val, bool) else DEFAULT_REPORT_MIN_MESSAGES


def format_report_summary_short(cfg: Any, locale: str | None = None) -> str:
    """格式化单群主菜单按钮上的紧凑报告状态标签（如 日·周·月 / 已关）。"""
    parts: list[str] = []
    if _bool_attr(cfg, "daily_enabled"):
        parts.append(t("adm.rpt.short.daily", locale))
    if _bool_attr(cfg, "weekly_enabled"):
        parts.append(t("adm.rpt.short.weekly", locale))
    if _bool_attr(cfg, "monthly_enabled"):
        parts.append(t("adm.rpt.short.monthly", locale))
    return "·".join(parts) if parts else t("adm.rpt.short.off", locale)


def render_admin_report_text(
    chat: Any,
    cfg: ChatReportConfig | None,
    *,
    locale: str | None = None,
) -> str:
    """渲染单群「📊 定时报告卡片」子面板正文。"""
    on_tag = t("adm.chat.tts_on", locale)
    off_tag = t("adm.chat.tts_off", locale)
    never = t("adm.rpt.never_sent", locale)

    last_d = (cfg.last_daily_period if isinstance(cfg, ChatReportConfig) and cfg.last_daily_period else never)
    last_w = (cfg.last_weekly_period if isinstance(cfg, ChatReportConfig) and cfg.last_weekly_period else never)
    last_m = (cfg.last_monthly_period if isinstance(cfg, ChatReportConfig) and cfg.last_monthly_period else never)

    return t(
        "adm.rpt.panel.body",
        locale,
        title=html.escape(chat.title or t("common.unknown_group", locale)),
        chat_id=chat.chat_id,
        tz=html.escape(str(getattr(chat, "timezone", None) or "Asia/Shanghai")),
        daily=on_tag if _bool_attr(cfg, "daily_enabled") else off_tag,
        weekly=on_tag if _bool_attr(cfg, "weekly_enabled") else off_tag,
        monthly=on_tag if _bool_attr(cfg, "monthly_enabled") else off_tag,
        min_msgs=_int_min_messages(cfg),
        last_daily=html.escape(last_d),
        last_weekly=html.escape(last_w),
        last_monthly=html.escape(last_m),
    )


def build_admin_report_keyboard(
    chat_id: int,
    cfg: ChatReportConfig | None,
    *,
    locale: str | None = None,
) -> InlineKeyboardMarkup:
    """构建单群定时报告卡片子面板键盘（三档开关 + 静默门槛 + 私聊即时预览）。"""
    d_on = _bool_attr(cfg, "daily_enabled")
    w_on = _bool_attr(cfg, "weekly_enabled")
    m_on = _bool_attr(cfg, "monthly_enabled")
    min_msgs = _int_min_messages(cfg)

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=t("adm.rpt.btn.daily_on" if d_on else "adm.rpt.btn.daily_off", locale),
                    callback_data=f"adm:rpt_tg:{chat_id}:daily",
                ),
                InlineKeyboardButton(
                    text=t("adm.rpt.btn.weekly_on" if w_on else "adm.rpt.btn.weekly_off", locale),
                    callback_data=f"adm:rpt_tg:{chat_id}:weekly",
                ),
                InlineKeyboardButton(
                    text=t("adm.rpt.btn.monthly_on" if m_on else "adm.rpt.btn.monthly_off", locale),
                    callback_data=f"adm:rpt_tg:{chat_id}:monthly",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=t("adm.rpt.btn.min_msgs", locale, val=min_msgs),
                    callback_data=f"adm:rpt_min:{chat_id}",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=t("adm.rpt.btn.preview_daily", locale),
                    callback_data=f"adm:rpt_prev:{chat_id}:daily",
                ),
                InlineKeyboardButton(
                    text=t("adm.rpt.btn.preview_weekly", locale),
                    callback_data=f"adm:rpt_prev:{chat_id}:weekly",
                ),
                InlineKeyboardButton(
                    text=t("adm.rpt.btn.preview_monthly", locale),
                    callback_data=f"adm:rpt_prev:{chat_id}:monthly",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=t("adm.btn.back_chat", locale),
                    callback_data=f"adm:menu:{chat_id}",
                ),
            ],
        ]
    )
