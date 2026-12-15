"""超管私聊控制台：🔊 TTS 供应商、音色、全局默认与按群语音设置的 HTML 文案与内联键盘渲染。"""

import html
import json
from collections.abc import Sequence
from typing import Any

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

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


def _safe_masked_key(api_key_enc: str | None) -> str:
    if not api_key_enc:
        return "未设置"
    try:
        return mask_api_key(decrypt_api_key(api_key_enc))
    except Exception:
        return "⚠️ 解密失败"


def _voice_short_label(voice: Any) -> str:
    prov = getattr(voice, "provider", None)
    prov_name = f"{prov.name}/" if prov and getattr(prov, "name", None) else ""
    return f"{prov_name}{voice.display_name}"


def _render_ttshub_text(
    global_cfg: Any, providers: Sequence[Any], *, tts_timeout: float | None = None
) -> str:
    """渲染「🔊 语音与 TTS 管理」总览文本。"""
    enabled = bool(global_cfg and global_cfg.enabled)
    status = "🟢 已开启" if enabled else "🔴 已关闭"
    default_voice = (
        html.escape(_voice_short_label(global_cfg.voice))
        if global_cfg and getattr(global_cfg, "voice", None)
        else "未设置"
    )
    auto_max, explicit_max = resolve_effective_thresholds(global_cfg, None)
    auto_disp = f"{auto_max} 字" if auto_max > 0 else "0（仅主动模式）"
    timeout_val = get_global_config().tts_timeout if tts_timeout is None else tts_timeout
    lines = [
        "🔊 <b>语音与 TTS 管理中心</b>\n",
        f"- <b>全局总开关</b>：{status}",
        f"- <b>全局默认音色</b>：<code>{default_voice}</code>",
        f"- <b>全局默认阈值</b>：短文本自动 <code>{auto_disp}</code> ｜ 主动上限 <code>{explicit_max} 字</code>",
        f"- <b>合成请求超时</b>：<code>{timeout_val:g}s</code>",
        f"- <b>已注册供应商</b>：<code>{len(providers)}</code> 家",
    ]
    if not providers:
        lines.append("\n💡 建议先添加 Fish Audio（OpenAI 兼容地址 <code>https://api.fish.audio/compat/v1</code>）并创建音色。")
    else:
        lines.append("\n点击下方供应商可管理旗下音色与试听，或调整全局默认配置。")
    return "\n".join(lines)


def _build_ttshub_keyboard(
    global_cfg: Any, providers: Sequence[Any], *, tts_timeout: float | None = None
) -> InlineKeyboardMarkup:
    enabled = bool(global_cfg and global_cfg.enabled)
    auto_max, explicit_max = resolve_effective_thresholds(global_cfg, None)
    timeout_val = get_global_config().tts_timeout if tts_timeout is None else tts_timeout
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text=f"⚡ 全局开关：{'🟢 已开启' if enabled else '🔴 已关闭'}",
                callback_data="adm:ttstoggle_global",
            ),
            InlineKeyboardButton(text="🎙️ 全局默认音色", callback_data="adm:ttsglobal_voice:0"),
        ],
        [
            InlineKeyboardButton(
                text=f"📏 自动阈值：{auto_max}字", callback_data="adm:ttsglobal_cfg:auto"
            ),
            InlineKeyboardButton(
                text=f"📐 主动上限：{explicit_max}字", callback_data="adm:ttsglobal_cfg:explicit"
            ),
        ],
        [
            InlineKeyboardButton(
                text=f"⏱️ 合成超时：{timeout_val:g}s", callback_data="adm:gc:e:tts_timeout"
            ),
        ],
    ]
    for prov in providers:
        v_cnt = len(getattr(prov, "voices", None) or [])
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"🏢 {truncate_label(prov.name, 20)}（{v_cnt} 音色）",
                    callback_data=f"adm:ttsprov:{prov.id}",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(text="➕ 新增 TTS 供应商", callback_data="adm:ttsprovadd"),
            InlineKeyboardButton(text="🔙 返回全局配置", callback_data="adm:gcfg"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _render_tts_provider_text(provider: Any) -> str:
    """渲染单个 TTS 供应商详情与旗下音色列表。"""
    proto_label = SUPPORTED_TTS_PROTOCOLS.get(provider.protocol, provider.protocol)
    masked = html.escape(_safe_masked_key(provider.api_key_enc))
    headers = getattr(provider, "extra_headers", None) or {}
    headers_disp = html.escape(json.dumps(headers, ensure_ascii=False)) if headers else "无"
    voices = getattr(provider, "voices", None) or []
    return (
        f"🏢 <b>TTS 供应商详情</b>\n\n"
        f"- <b>名称</b>：{html.escape(provider.name)}\n"
        f"- <b>协议驱动</b>：<code>{html.escape(provider.protocol)}</code>（{html.escape(proto_label)}）\n"
        f"- <b>API Base</b>：<code>{html.escape(provider.api_base)}</code>\n"
        f"- <b>API Key</b>：<code>{masked}</code>\n"
        f"- <b>扩展请求头</b>：<code>{headers_disp}</code>\n"
        f"- <b>旗下音色</b>：<code>{len(voices)}</code> 个\n\n"
        "点击下方音色查看详情或试听测试。"
    )


def _build_tts_provider_keyboard(provider: Any) -> InlineKeyboardMarkup:
    pid = provider.id
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(text="✏️ 改名", callback_data=f"adm:ttsprovedit:{pid}:name"),
            InlineKeyboardButton(text="🔗 改 Base", callback_data=f"adm:ttsprovedit:{pid}:base"),
        ],
        [
            InlineKeyboardButton(text="🔑 换 Key", callback_data=f"adm:ttsprovedit:{pid}:key"),
            InlineKeyboardButton(
                text="🧾 扩展请求头", callback_data=f"adm:ttsprovedit:{pid}:headers"
            ),
        ],
    ]
    for v in getattr(provider, "voices", None) or []:
        label = f"🎙️ {truncate_label(v.display_name, 16)} ({truncate_label(v.model_key, 16)})"
        rows.append([InlineKeyboardButton(text=label, callback_data=f"adm:ttsvoice:{v.id}")])
    rows.append(
        [
            InlineKeyboardButton(text="➕ 新增音色", callback_data=f"adm:ttsvoiceadd:{pid}"),
            InlineKeyboardButton(text="📥 导入示例音色", callback_data=f"adm:ttsvoice_import:{pid}"),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(text="🗑️ 删除供应商", callback_data=f"adm:ttsprovdel:{pid}"),
            InlineKeyboardButton(text="🔙 返回 TTS 中心", callback_data="adm:ttshub"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _render_tts_voice_text(voice: Any, is_global_default: bool) -> str:
    """渲染单个 TTS 音色详情。"""
    prov_name = html.escape(voice.provider.name) if getattr(voice, "provider", None) else "未知"
    syntax_label = EMOTION_SYNTAX_LABELS.get(voice.emotion_syntax, voice.emotion_syntax)
    voice_id_disp = html.escape(voice.voice_id) if voice.voice_id else "（模型默认音色）"
    price_disp = (
        f"{voice.price_per_m_bytes:g} Credits / 1M UTF-8 字节"
        if voice.price_per_m_bytes > 0
        else "0（免费档）"
    )
    default_badge = " ⭐ <b>当前全局默认</b>" if is_global_default else ""
    return (
        f"🎙️ <b>TTS 音色详情</b>{default_badge}\n\n"
        f"- <b>所属供应商</b>：{prov_name}\n"
        f"- <b>音色名称</b>：{html.escape(voice.display_name)}\n"
        f"- <b>模型标识</b>：<code>{html.escape(voice.model_key)}</code>\n"
        f"- <b>Voice ID</b>：<code>{voice_id_disp}</code>\n"
        f"- <b>情绪控制</b>：{html.escape(syntax_label)} (<code>{html.escape(voice.emotion_syntax)}</code>)\n"
        f"- <b>语速 / 格式</b>：<code>{voice.speed:.2f}x</code> ｜ <code>{html.escape(voice.response_format)}</code>\n"
        f"- <b>计费单价</b>：<code>{price_disp}</code>\n\n"
        "点击「🔊 试听测试」可立即在私聊中发送一条实测语音条。"
    )


def _build_tts_voice_keyboard(voice: Any, is_global_default: bool) -> InlineKeyboardMarkup:
    vid = voice.id
    pid = voice.provider_id
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(text="🔊 试听测试", callback_data=f"adm:ttsvoicetest:{vid}"),
            InlineKeyboardButton(
                text="✅ 已为全局默认" if is_global_default else "⭐ 设为全局默认",
                callback_data=f"adm:ttsglobal_setv:{vid}",
            ),
        ],
        [
            InlineKeyboardButton(text="✏️ 改名称", callback_data=f"adm:ttsvoiceedit:{vid}:name"),
            InlineKeyboardButton(text="🧠 改模型", callback_data=f"adm:ttsvoiceedit:{vid}:model"),
        ],
        [
            InlineKeyboardButton(
                text="🆔 改 Voice ID", callback_data=f"adm:ttsvoiceedit:{vid}:voice_id"
            ),
            InlineKeyboardButton(
                text=f"🎭 情绪：{voice.emotion_syntax}", callback_data=f"adm:ttsvoicesyntax:{vid}"
            ),
        ],
        [
            InlineKeyboardButton(
                text=f"⏩ 语速：{voice.speed:.2f}x", callback_data=f"adm:ttsvoiceedit:{vid}:speed"
            ),
            InlineKeyboardButton(
                text=f"🎧 格式：{voice.response_format}", callback_data=f"adm:ttsvoicefmt:{vid}"
            ),
        ],
        [
            InlineKeyboardButton(
                text=f"💰 单价：{voice.price_per_m_bytes:g}",
                callback_data=f"adm:ttsvoiceedit:{vid}:price",
            ),
            InlineKeyboardButton(text="🗑️ 删除音色", callback_data=f"adm:ttsvoicedel:{vid}"),
        ],
        [InlineKeyboardButton(text="🔙 返回供应商", callback_data=f"adm:ttsprov:{pid}")],
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _render_chat_tts_text(chat: Any, global_cfg: Any, chat_cfg: Any) -> str:
    """渲染按群「🔊 语音设置」子面板正文。"""
    safe_title = html.escape(chat.title or "未知群组")
    global_on = bool(global_cfg and global_cfg.enabled)
    group_on = bool(chat_cfg and chat_cfg.enabled)
    voice, source = describe_effective_voice(chat_cfg, chat, global_cfg)
    auto_max, explicit_max = resolve_effective_thresholds(global_cfg, chat_cfg)

    global_warn = (
        "\n⚠️ <b>注意</b>：全局 TTS 总开关当前已关闭，开启前本群不会生成语音。\n"
        if not global_on
        else ""
    )
    if voice is not None:
        src_label = VOICE_SOURCE_LABELS.get(source, source)
        voice_line = f"<code>{html.escape(_voice_short_label(voice))}</code>（{src_label}）"
    else:
        voice_line = "未配置（请先在全局、人设或本群指定音色）"

    auto_suffix = "（群覆写）" if chat_cfg and chat_cfg.auto_max_chars is not None else "（继承全局）"
    exp_suffix = (
        "（群覆写）" if chat_cfg and chat_cfg.explicit_max_chars is not None else "（继承全局）"
    )
    auto_disp = f"{auto_max} 字" if auto_max > 0 else "0（仅主动模式）"

    return (
        f"🔊 <b>群组语音设置 (TTS)</b>\n"
        f"<b>{safe_title}</b> (<code>{chat.chat_id}</code>)\n"
        f"{global_warn}\n"
        f"- <b>本群开关</b>：{'🟢 已开启' if group_on else '🔴 已关闭'}\n"
        f"- <b>当前生效音色</b>：{voice_line}\n"
        f"- <b>短文本自动阈值</b>：<code>{auto_disp}</code> {auto_suffix}\n"
        f"- <b>主动请求上限</b>：<code>{explicit_max} 字</code> {exp_suffix}\n\n"
        "音色优先级：群组独立覆盖 &gt; 预设人设默认 &gt; 全局默认。"
    )


def _build_chat_tts_keyboard(chat: Any, global_cfg: Any, chat_cfg: Any) -> InlineKeyboardMarkup:
    cid = chat.chat_id
    group_on = bool(chat_cfg and chat_cfg.enabled)
    auto_max, explicit_max = resolve_effective_thresholds(global_cfg, chat_cfg)
    has_override = bool(chat_cfg and chat_cfg.voice_id is not None)
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text=f"🔊 本群语音：{'🟢 已开启' if group_on else '🔴 已关闭'}",
                callback_data=f"adm:ttstoggle:{cid}",
            ),
            InlineKeyboardButton(text="🎧 试听当前音色", callback_data=f"adm:ttschat_test:{cid}"),
        ],
        [
            InlineKeyboardButton(
                text="🎙️ 指定群专属音色", callback_data=f"adm:ttschat_voice:{cid}:0"
            ),
            InlineKeyboardButton(
                text="↩️ 恢复音色继承" if has_override else "🌐 音色：继承中",
                callback_data=f"adm:ttschat_clearv:{cid}" if has_override else "adm:noop",
            ),
        ],
        [
            InlineKeyboardButton(
                text=f"📏 自动阈值：{auto_max}字", callback_data=f"adm:ttschat_cfg:{cid}:auto"
            ),
            InlineKeyboardButton(
                text=f"📐 主动上限：{explicit_max}字",
                callback_data=f"adm:ttschat_cfg:{cid}:explicit",
            ),
        ],
        [InlineKeyboardButton(text="🔙 返回群组设置", callback_data=f"adm:menu:{cid}")],
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _build_tts_voice_picker_keyboard(
    voices: Sequence[Any],
    select_prefix: str,
    current_voice_id: int | None,
    clear_callback: str | None,
    back_callback: str,
    clear_label: str = "🗑️ 清除绑定（恢复继承）",
    page: int = 0,
    page_prefix: str | None = None,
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
            [InlineKeyboardButton(text="（暂无已注册音色，请先在 TTS 中心添加）", callback_data="adm:ttshub")]
        )
    elif page_prefix:
        nav_row = _build_pagination_row(cur_page, total_pages, page_prefix)
        if nav_row:
            rows.append(nav_row)
    if clear_callback and current_voice_id is not None:
        rows.append([InlineKeyboardButton(text=clear_label, callback_data=clear_callback)])
    rows.append([InlineKeyboardButton(text="🔙 返回", callback_data=back_callback)])
    return InlineKeyboardMarkup(inline_keyboard=rows)
