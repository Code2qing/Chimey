"""Telegram 语音+文本单气泡发送与三入口统一 TTS 交付编排。"""

import asyncio
import html
import logging
import re
from dataclasses import dataclass
from typing import Any

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.types import BufferedInputFile, Message

from src.bot.utils.sender import markdown_to_telegram_html, safe_send_message
from src.bot.utils.typing import keep_chat_action_alive, stop_typing_task
from src.i18n import t
from src.services.billing import LLMCallUsage
from src.services.tts.script import parse_tts_directive
from src.services.tts.service import tts_service
from src.services.tts.types import ResolvedTTSConfig, TTSAudioResult

logger = logging.getLogger("chimey.voice_delivery")

TELEGRAM_CAPTION_MAX_LENGTH = 1024
_MAX_VOICE_ATTEMPTS = 3
_HTML_TAG_STRIP_RE = re.compile(r"<[^>]+>")


@dataclass(slots=True)
class PreparedTTSDelivery:
    """单次回复经 `<tts>` 解析与（按需）合成后的交付载荷。"""

    clean_text: str
    audio: TTSAudioResult | None = None
    usage: LLMCallUsage | None = None
    notice: str | None = None
    mode: str = "none"


def append_tts_notice(text: str, notice: str | None) -> str:
    """将超限或主动语音失败提示优雅附在展示正文末尾。"""
    if not notice:
        return text
    base = text.rstrip()
    return f"{base}\n\n{notice}" if base else notice


def attach_tts_usage(reply_obj: Any, usage: LLMCallUsage | None) -> None:
    """将本次 TTS 积分消耗追加到 AgentChatResponse（若支持），供统一结算与积分尾巴展示。"""
    if usage is None or not hasattr(reply_obj, "usage_records"):
        return
    records = getattr(reply_obj, "usage_records", None)
    if isinstance(records, list):
        records.append(usage)
    if hasattr(reply_obj, "total_credits"):
        current = float(getattr(reply_obj, "total_credits", 0.0) or 0.0)
        reply_obj.total_credits = current + float(usage.credits_cost or 0.0)


def _is_reply_target_missing(err_str: str) -> bool:
    return "replied" in err_str and "not found" in err_str


def _is_caption_too_long(err_str: str) -> bool:
    return "caption" in err_str and (
        "too long" in err_str or "too_long" in err_str or "length" in err_str
    )


def _utf16_code_units(text: str) -> int:
    """计算 Telegram 实体与字幕上限口径的 UTF-16 码元长度。"""
    return len(text.encode("utf-16-le")) // 2


def _rendered_caption_utf16_len(formatted_text: str, parse_mode: str | None) -> int:
    if parse_mode == "HTML":
        plain = html.unescape(_HTML_TAG_STRIP_RE.sub("", formatted_text))
        return _utf16_code_units(plain)
    return _utf16_code_units(formatted_text)


def _is_parse_error(err_str: str) -> bool:
    return any(kw in err_str for kw in ("parse", "entity", "tag", "end of", "matched"))


async def _send_pure_voice(
    bot: Bot,
    chat_id: int,
    audio_bytes: bytes,
    file_ext: str,
    reply_to_message_id: int | None,
) -> Message:
    """发送不带 caption 的纯语音条（带 reply 目标失效降级）。"""
    rid = reply_to_message_id
    for attempt in range(2):
        voice_file = BufferedInputFile(audio_bytes, filename=f"voice.{file_ext}")
        try:
            return await bot.send_voice(
                chat_id=chat_id, voice=voice_file, reply_to_message_id=rid
            )
        except TelegramBadRequest as exc:
            if attempt == 0 and rid is not None and _is_reply_target_missing(str(exc).lower()):
                rid = None
                continue
            raise
    raise RuntimeError("unreachable")


async def _try_send_single_voice_bubble(
    bot: Bot,
    chat_id: int,
    audio_bytes: bytes,
    file_ext: str,
    display_text: str,
    reply_to_message_id: int | None,
    parse_mode: str | None,
) -> Message | None:
    """尝试用单气泡 `send_voice(caption=...)` 发送；若 caption 超长返回 None 交由拆分路径。"""
    formatted = markdown_to_telegram_html(display_text) if parse_mode == "HTML" else display_text
    if _rendered_caption_utf16_len(formatted, parse_mode) > TELEGRAM_CAPTION_MAX_LENGTH:
        return None
    caption_to_send, pm, rid = formatted, parse_mode, reply_to_message_id
    for attempt in range(_MAX_VOICE_ATTEMPTS):
        voice_file = BufferedInputFile(audio_bytes, filename=f"voice.{file_ext}")
        try:
            return await bot.send_voice(
                chat_id=chat_id,
                voice=voice_file,
                caption=caption_to_send,
                reply_to_message_id=rid,
                parse_mode=pm,
            )
        except TelegramBadRequest as exc:
            err_str = str(exc).lower()
            if _is_caption_too_long(err_str):
                return None
            if attempt == _MAX_VOICE_ATTEMPTS - 1:
                raise
            if rid is not None and _is_reply_target_missing(err_str):
                rid = None
                logger.warning("[safe_send_voice_with_text] Reply target missing, retrying without reply_to.")
            elif pm is not None and _is_parse_error(err_str):
                caption_to_send, pm = display_text, None
                logger.warning("[safe_send_voice_with_text] HTML parse error, downgraded caption to plain text.")
            else:
                raise
    return None


async def safe_send_voice_with_text(
    bot: Bot,
    chat_id: int,
    audio_bytes: bytes,
    file_ext: str,
    display_text: str,
    reply_to_message_id: int | None = None,
    parse_mode: str | None = "HTML",
) -> tuple[list[Message], list[Message]]:
    """发送「语音 + 文本」：优先单气泡 `send_voice(caption=...)`，超 1024 字自动拆为语音 + 紧随文本。

    Returns:
        `(all_sent_messages, text_carrying_messages)`，后者用于回推记忆流避免重复入库。
    """
    single = await _try_send_single_voice_bubble(
        bot, chat_id, audio_bytes, file_ext, display_text, reply_to_message_id, parse_mode
    )
    if single is not None:
        return [single], [single]

    voice_msg = await _send_pure_voice(bot, chat_id, audio_bytes, file_ext, reply_to_message_id)
    text_msgs = await safe_send_message(
        bot=bot,
        chat_id=chat_id,
        text=display_text,
        reply_to_message_id=voice_msg.message_id,
        parse_mode=parse_mode,
    )
    return [voice_msg, *text_msgs], text_msgs


async def deliver_voice_or_text(
    bot: Bot,
    chat_id: int,
    display_text: str,
    delivery: PreparedTTSDelivery,
    reply_to_message_id: int | None = None,
    parse_mode: str | None = "HTML",
    fallback_sender: Any = safe_send_message,
) -> list[Message]:
    """统一发送封装：有合成音频时优先单气泡发语音+文本，异常则无缝降级为 fallback_sender 纯文本发送。"""
    if delivery.audio is not None:
        try:
            _, text_msgs = await safe_send_voice_with_text(
                bot=bot,
                chat_id=chat_id,
                audio_bytes=delivery.audio.audio_bytes,
                file_ext=delivery.audio.file_ext,
                display_text=display_text,
                reply_to_message_id=reply_to_message_id,
                parse_mode=parse_mode,
            )
            if text_msgs:
                return text_msgs
        except TelegramRetryAfter:
            raise
        except Exception as exc:
            logger.warning("发送语音消息失败，降级为纯文本发送 (chat=%s): %s", chat_id, exc)
    if not (display_text or "").strip():
        return []
    return await fallback_sender(
        bot=bot,
        chat_id=chat_id,
        text=display_text,
        reply_to_message_id=reply_to_message_id,
        parse_mode=parse_mode,
    )


async def prepare_and_synthesize_tts(
    bot: Bot,
    action_chat_id: int,
    raw_reply: str,
    tts_config: ResolvedTTSConfig | None,
    scene: str = "tts",
    source_chat_id: int | None = None,
    show_record_action: bool = True,
    locale: str | None = None,
) -> PreparedTTSDelivery:
    """解析 `<tts>` 指令并在需要时执行语音合成（含 record_voice 动画与异常降级）。"""
    clean_text, decision = parse_tts_directive(raw_reply, tts_config, locale=locale)
    target_chat_id = source_chat_id if source_chat_id is not None else action_chat_id
    if tts_config is None or not decision.should_synthesize:
        if tts_config is not None:
            logger.info(
                "🔇 [TTS Skipped] Chat: %s | Voice: %s (%s) | Mode: %s | "
                "SpokenChars: %d (auto<=%d, explicit<=%d) | Reason: %s",
                target_chat_id,
                tts_config.voice_display_name,
                tts_config.voice_source,
                decision.mode,
                decision.spoken_char_count,
                tts_config.auto_max_chars,
                tts_config.explicit_max_chars,
                decision.skip_reason or "unknown",
            )
        return PreparedTTSDelivery(
            clean_text=clean_text,
            notice=decision.notice,
            mode=decision.mode,
        )

    record_task: asyncio.Task[Any] | None = None
    if show_record_action:
        record_task = asyncio.create_task(
            keep_chat_action_alive(bot, action_chat_id, action="record_voice")
        )
    try:
        audio, usage = await tts_service.synthesize(
            tts_cfg=tts_config,
            script=decision.script,
            scene=scene,
            chat_id=source_chat_id if source_chat_id is not None else action_chat_id,
            locale=locale,
        )
        return PreparedTTSDelivery(
            clean_text=clean_text,
            audio=audio,
            usage=usage,
            mode=decision.mode,
        )
    except Exception as exc:
        logger.warning(
            "🔇 TTS 语音合成失败，降级为纯文本回复 (chat=%s, mode=%s, provider=%s): %s",
            source_chat_id if source_chat_id is not None else action_chat_id,
            decision.mode,
            tts_config.provider_name,
            exc,
        )
        notice = t("tts.explicit_failure", locale) if decision.mode == "explicit" else None
        return PreparedTTSDelivery(
            clean_text=clean_text,
            notice=notice,
            mode=decision.mode,
        )
    finally:
        if record_task is not None:
            await stop_typing_task(record_task)
