"""超管私聊控制台：🔊 TTS 供应商、音色、全局默认与按群语音设置的 HTML 文案与内联键盘渲染。"""

import html
import json
from collections.abc import Sequence
from typing import Any

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from src.i18n import t
from src.services.global_config import get_global_config
from src.services.llm_config import decrypt_api_key, mask_api_key
from src.services.persona import truncate_label
from src.services.tts import (
    EMOTION_SYNTAX_LABELS,
    SUPPORTED_TTS_PROTOCOLS,
    VOICE_SOURCE_LABELS,
    describe_effective_voice,
    resolve_effective_thresholds,
)

from .utils import _build_pagination_row, _grid_buttons, _paginate_items

TTS_VOICES_PAGE_SIZE = 8


def _tts_proto_label(protocol: str, locale: str | None = None) -> str:
    key = f"admin_tts.proto.{protocol}"
    val = t(key, locale)
    return val if val != key else SUPPORTED_TTS_PROTOCOLS.get(protocol, protocol)


def _tts_syntax_label(syntax: str, locale: str | None = None) -> str:
    key = f"admin_tts.syntax.{syntax}"
    val = t(key, locale)
    return val if val != key else EMOTION_SYNTAX_LABELS.get(syntax, syntax)


def _tts_source_label(source: str, locale: str | None = None) -> str:
    key = f"admin_tts.source.{source}"
    val = t(key, locale)
    return val if val != key else VOICE_SOURCE_LABELS.get(source, source)


def _safe_masked_key(api_key_enc: str | None, *, locale: str | None = None) -> str:
    if not api_key_enc:
        return t("admin_tts.key.unset", locale)
    try:
        return mask_api_key(decrypt_api_key(api_key_enc, locale=locale), locale=locale)
    except Exception:
        return t("admin_tts.key.decrypt_fail", locale)


def _voice_short_label(voice: Any) -> str:
    prov = getattr(voice, "provider", None)
    prov_name = f"{prov.name}/" if prov and getattr(prov, "name", None) else ""
    return f"{prov_name}{voice.display_name}"


def _render_ttshub_text(
    global_cfg: Any,
    providers: Sequence[Any],
    *,
    tts_timeout: float | None = None,
    locale: str | None = None,
) -> str:
    """渲染「🔊 语音与 TTS 管理」总览文本。"""
    enabled = bool(global_cfg and global_cfg.enabled)
    status = t("admin_tts.status.on" if enabled else "admin_tts.status.off", locale)
    default_voice = (
        html.escape(_voice_short_label(global_cfg.voice))
        if global_cfg and getattr(global_cfg, "voice", None)
        else t("admin_tts.key.unset", locale)
    )
    auto_max, explicit_max = resolve_effective_thresholds(global_cfg, None)
    auto_disp = (
        t("admin_tts.auto.chars", locale, count=auto_max)
        if auto_max > 0
        else t("admin_tts.auto.explicit_only", locale)
    )
    timeout_val = get_global_config().tts_timeout if tts_timeout is None else tts_timeout
    lines = [
        t("admin_tts.hub.title", locale),
        t("admin_tts.hub.line_switch", locale, status=status),
        t("admin_tts.hub.line_voice", locale, voice=default_voice),
        t("admin_tts.hub.line_thresholds", locale, auto=auto_disp, explicit=explicit_max),
        t("admin_tts.hub.line_timeout", locale, timeout=f"{timeout_val:g}"),
        t("admin_tts.hub.line_providers", locale, count=len(providers)),
        t("admin_tts.hub.tip_nonempty" if providers else "admin_tts.hub.tip_empty", locale),
    ]
    return "\n".join(lines)


def _build_ttshub_keyboard(
    global_cfg: Any,
    providers: Sequence[Any],
    *,
    tts_timeout: float | None = None,
    locale: str | None = None,
) -> InlineKeyboardMarkup:
    enabled = bool(global_cfg and global_cfg.enabled)
    status = t("admin_tts.status.on" if enabled else "admin_tts.status.off", locale)
    auto_max, explicit_max = resolve_effective_thresholds(global_cfg, None)
    timeout_val = get_global_config().tts_timeout if tts_timeout is None else tts_timeout
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text=t("admin_tts.hub.btn_switch", locale, status=status),
                callback_data="adm:ttstoggle_global",
            ),
            InlineKeyboardButton(
                text=t("admin_tts.hub.btn_default_voice", locale),
                callback_data="adm:ttsglobal_voice:0",
            ),
        ],
        [
            InlineKeyboardButton(
                text=t("admin_tts.hub.btn_auto", locale, count=auto_max),
                callback_data="adm:ttsglobal_cfg:auto",
            ),
            InlineKeyboardButton(
                text=t("admin_tts.hub.btn_explicit", locale, count=explicit_max),
                callback_data="adm:ttsglobal_cfg:explicit",
            ),
        ],
        [
            InlineKeyboardButton(
                text=t("admin_tts.hub.btn_timeout", locale, timeout=f"{timeout_val:g}"),
                callback_data="adm:gc:e:tts_timeout",
            ),
        ],
    ]
    for prov in providers:
        v_cnt = len(getattr(prov, "voices", None) or [])
        rows.append(
            [
                InlineKeyboardButton(
                    text=t(
                        "admin_tts.hub.btn_provider",
                        locale,
                        name=truncate_label(prov.name, 20),
                        count=v_cnt,
                    ),
                    callback_data=f"adm:ttsprov:{prov.id}",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                text=t("admin_tts.hub.btn_add_provider", locale), callback_data="adm:ttsprovadd"
            ),
            InlineKeyboardButton(
                text=t("admin_tts.hub.btn_back_gcfg", locale), callback_data="adm:gcfg"
            ),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _render_tts_provider_text(provider: Any, *, locale: str | None = None) -> str:
    """渲染单个 TTS 供应商详情与旗下音色列表。"""
    proto_label = _tts_proto_label(provider.protocol, locale)
    masked = html.escape(_safe_masked_key(provider.api_key_enc, locale=locale))
    headers = getattr(provider, "extra_headers", None) or {}
    headers_disp = (
        html.escape(json.dumps(headers, ensure_ascii=False))
        if headers
        else t("admin_tts.prov.none", locale)
    )
    voices = getattr(provider, "voices", None) or []
    return t(
        "admin_tts.prov.body",
        locale,
        name=html.escape(provider.name),
        protocol=html.escape(provider.protocol),
        proto_label=html.escape(proto_label),
        api_base=html.escape(provider.api_base),
        masked=masked,
        headers=headers_disp,
        count=len(voices),
    )


def _build_tts_provider_keyboard(
    provider: Any, *, locale: str | None = None
) -> InlineKeyboardMarkup:
    pid = provider.id
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text=t("admin_tts.prov.btn_rename", locale),
                callback_data=f"adm:ttsprovedit:{pid}:name",
            ),
            InlineKeyboardButton(
                text=t("admin_tts.prov.btn_base", locale),
                callback_data=f"adm:ttsprovedit:{pid}:base",
            ),
        ],
        [
            InlineKeyboardButton(
                text=t("admin_tts.prov.btn_key", locale),
                callback_data=f"adm:ttsprovedit:{pid}:key",
            ),
            InlineKeyboardButton(
                text=t("admin_tts.prov.btn_headers", locale),
                callback_data=f"adm:ttsprovedit:{pid}:headers",
            ),
        ],
    ]
    for v in getattr(provider, "voices", None) or []:
        label = f"🎙️ {truncate_label(v.display_name, 16)} ({truncate_label(v.model_key, 16)})"
        rows.append([InlineKeyboardButton(text=label, callback_data=f"adm:ttsvoice:{v.id}")])
    rows.append(
        [
            InlineKeyboardButton(
                text=t("admin_tts.prov.btn_add_voice", locale),
                callback_data=f"adm:ttsvoiceadd:{pid}",
            ),
            InlineKeyboardButton(
                text=t("admin_tts.prov.btn_import", locale),
                callback_data=f"adm:ttsvoice_import:{pid}",
            ),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text=t("admin_tts.prov.btn_delete", locale),
                callback_data=f"adm:ttsprovdel:{pid}",
            ),
            InlineKeyboardButton(
                text=t("admin_tts.prov.btn_back_hub", locale), callback_data="adm:ttshub"
            ),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _render_tts_voice_text(
    voice: Any, is_global_default: bool, *, locale: str | None = None
) -> str:
    """渲染单个 TTS 音色详情。"""
    prov_name = (
        html.escape(voice.provider.name)
        if getattr(voice, "provider", None)
        else t("admin_tts.voice.unknown_prov", locale)
    )
    syntax_label = _tts_syntax_label(voice.emotion_syntax, locale)
    voice_id_disp = (
        html.escape(voice.voice_id) if voice.voice_id else t("admin_tts.voice.default_id", locale)
    )
    price_disp = (
        t("admin_tts.voice.price_paid", locale, price=f"{voice.price_per_m_bytes:g}")
        if voice.price_per_m_bytes > 0
        else t("admin_tts.voice.price_free", locale)
    )
    default_badge = t("admin_tts.voice.default_badge", locale) if is_global_default else ""
    return t(
        "admin_tts.voice.body",
        locale,
        badge=default_badge,
        prov_name=prov_name,
        display_name=html.escape(voice.display_name),
        model_key=html.escape(voice.model_key),
        voice_id=voice_id_disp,
        syntax_label=html.escape(syntax_label),
        syntax=html.escape(voice.emotion_syntax),
        speed=f"{voice.speed:.2f}",
        fmt=html.escape(voice.response_format),
        price=price_disp,
    )


def _build_tts_voice_keyboard(
    voice: Any, is_global_default: bool, *, locale: str | None = None
) -> InlineKeyboardMarkup:
    vid = voice.id
    pid = voice.provider_id
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text=t("admin_tts.voice.btn_preview", locale),
                callback_data=f"adm:ttsvoicetest:{vid}",
            ),
            InlineKeyboardButton(
                text=t(
                    "admin_tts.voice.btn_is_default"
                    if is_global_default
                    else "admin_tts.voice.btn_set_default",
                    locale,
                ),
                callback_data=f"adm:ttsglobal_setv:{vid}",
            ),
        ],
        [
            InlineKeyboardButton(
                text=t("admin_tts.voice.btn_name", locale),
                callback_data=f"adm:ttsvoiceedit:{vid}:name",
            ),
            InlineKeyboardButton(
                text=t("admin_tts.voice.btn_model", locale),
                callback_data=f"adm:ttsvoiceedit:{vid}:model",
            ),
        ],
        [
            InlineKeyboardButton(
                text=t("admin_tts.voice.btn_voice_id", locale),
                callback_data=f"adm:ttsvoiceedit:{vid}:voice_id",
            ),
            InlineKeyboardButton(
                text=t("admin_tts.voice.btn_syntax", locale, syntax=voice.emotion_syntax),
                callback_data=f"adm:ttsvoicesyntax:{vid}",
            ),
        ],
        [
            InlineKeyboardButton(
                text=t("admin_tts.voice.btn_speed", locale, speed=f"{voice.speed:.2f}"),
                callback_data=f"adm:ttsvoiceedit:{vid}:speed",
            ),
            InlineKeyboardButton(
                text=t("admin_tts.voice.btn_format", locale, fmt=voice.response_format),
                callback_data=f"adm:ttsvoicefmt:{vid}",
            ),
        ],
        [
            InlineKeyboardButton(
                text=t("admin_tts.voice.btn_price", locale, price=f"{voice.price_per_m_bytes:g}"),
                callback_data=f"adm:ttsvoiceedit:{vid}:price",
            ),
            InlineKeyboardButton(
                text=t("admin_tts.voice.btn_delete", locale),
                callback_data=f"adm:ttsvoicedel:{vid}",
            ),
        ],
        [
            InlineKeyboardButton(
                text=t("admin_tts.voice.btn_back_prov", locale), callback_data=f"adm:ttsprov:{pid}"
            )
        ],
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _render_chat_tts_text(
    chat: Any, global_cfg: Any, chat_cfg: Any, *, locale: str | None = None
) -> str:
    """渲染按群「🔊 语音设置」子面板正文。"""
    safe_title = html.escape(chat.title or t("admin_tts.chat.unknown", locale))
    global_on = bool(global_cfg and global_cfg.enabled)
    group_on = bool(chat_cfg and chat_cfg.enabled)
    voice, source = describe_effective_voice(chat_cfg, chat, global_cfg)
    auto_max, explicit_max = resolve_effective_thresholds(global_cfg, chat_cfg)

    global_warn = t("admin_tts.chat.global_warn", locale) if not global_on else ""
    if voice is not None:
        src_label = _tts_source_label(source, locale)
        voice_line = t(
            "admin_tts.chat.voice_line",
            locale,
            voice=html.escape(_voice_short_label(voice)),
            source=src_label,
        )
    else:
        voice_line = t("admin_tts.chat.voice_unset", locale)

    auto_suffix = t(
        "admin_tts.chat.suffix_override"
        if (chat_cfg and chat_cfg.auto_max_chars is not None)
        else "admin_tts.chat.suffix_inherit",
        locale,
    )
    exp_suffix = t(
        "admin_tts.chat.suffix_override"
        if (chat_cfg and chat_cfg.explicit_max_chars is not None)
        else "admin_tts.chat.suffix_inherit",
        locale,
    )
    auto_disp = (
        t("admin_tts.auto.chars", locale, count=auto_max)
        if auto_max > 0
        else t("admin_tts.auto.explicit_only", locale)
    )
    status = t("admin_tts.status.on" if group_on else "admin_tts.status.off", locale)
    return t(
        "admin_tts.chat.body",
        locale,
        title=safe_title,
        chat_id=chat.chat_id,
        global_warn=global_warn,
        status=status,
        voice_line=voice_line,
        auto=auto_disp,
        auto_suffix=auto_suffix,
        explicit=explicit_max,
        exp_suffix=exp_suffix,
    )


def _build_chat_tts_keyboard(
    chat: Any, global_cfg: Any, chat_cfg: Any, *, locale: str | None = None
) -> InlineKeyboardMarkup:
    cid = chat.chat_id
    group_on = bool(chat_cfg and chat_cfg.enabled)
    status = t("admin_tts.status.on" if group_on else "admin_tts.status.off", locale)
    auto_max, explicit_max = resolve_effective_thresholds(global_cfg, chat_cfg)
    has_override = bool(chat_cfg and chat_cfg.voice_id is not None)
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text=t("admin_tts.chat.btn_switch", locale, status=status),
                callback_data=f"adm:ttstoggle:{cid}",
            ),
            InlineKeyboardButton(
                text=t("admin_tts.chat.btn_preview", locale),
                callback_data=f"adm:ttschat_test:{cid}",
            ),
        ],
        [
            InlineKeyboardButton(
                text=t("admin_tts.chat.btn_set_voice", locale),
                callback_data=f"adm:ttschat_voice:{cid}:0",
            ),
            InlineKeyboardButton(
                text=t(
                    "admin_tts.chat.btn_clear_voice"
                    if has_override
                    else "admin_tts.chat.btn_inheriting",
                    locale,
                ),
                callback_data=f"adm:ttschat_clearv:{cid}" if has_override else "adm:noop",
            ),
        ],
        [
            InlineKeyboardButton(
                text=t("admin_tts.hub.btn_auto", locale, count=auto_max),
                callback_data=f"adm:ttschat_cfg:{cid}:auto",
            ),
            InlineKeyboardButton(
                text=t("admin_tts.hub.btn_explicit", locale, count=explicit_max),
                callback_data=f"adm:ttschat_cfg:{cid}:explicit",
            ),
        ],
        [
            InlineKeyboardButton(
                text=t("admin_tts.chat.btn_back_group", locale), callback_data=f"adm:menu:{cid}"
            )
        ],
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _build_tts_voice_picker_keyboard(
    voices: Sequence[Any],
    select_prefix: str,
    current_voice_id: int | None,
    clear_callback: str | None,
    back_callback: str,
    clear_label: str | None = None,
    page: int = 0,
    page_prefix: str | None = None,
    *,
    locale: str | None = None,
) -> InlineKeyboardMarkup:
    """通用带分页与截断的音色选择键盘（复用于全局默认、群覆盖、预设人设绑定）。"""
    page_items, cur_page, total_pages = _paginate_items(voices, page, TTS_VOICES_PAGE_SIZE)
    btns = [
        InlineKeyboardButton(
            text=f"{'✅ ' if v.id == current_voice_id else ''}{truncate_label(_voice_short_label(v), 28)}",
            callback_data=f"{select_prefix}:{v.id}",
        )
        for v in page_items
    ]
    rows = _grid_buttons(btns, cols=1)
    if not voices:
        rows.append(
            [InlineKeyboardButton(text=t("admin_tts.picker.empty", locale), callback_data="adm:ttshub")]
        )
    elif page_prefix:
        nav_row = _build_pagination_row(cur_page, total_pages, page_prefix, locale=locale)
        if nav_row:
            rows.append(nav_row)
    if clear_callback and current_voice_id is not None:
        eff_clear = clear_label or t("admin_tts.picker.clear_default", locale)
        rows.append([InlineKeyboardButton(text=eff_clear, callback_data=clear_callback)])
    rows.append([InlineKeyboardButton(text=t("admin_tts.picker.btn_back", locale), callback_data=back_callback)])
    return InlineKeyboardMarkup(inline_keyboard=rows)
