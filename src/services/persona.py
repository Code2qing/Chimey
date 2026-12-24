"""群组人设与预设人设领域辅助函数（Single Source of Truth）。"""

import logging
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm import InstanceState

from src.i18n import t

logger = logging.getLogger("chimey.persona")

PERSONA_NAME_MAX_LEN = 64
PERSONA_DESC_MAX_LEN = 256
PERSONA_PROMPT_MAX_LEN = 4000
PERSONA_PROMPT_PREVIEW_LEN = 500
PERSONA_BTN_NAME_MAX_LEN = 12


class PersonaValidationError(ValueError):
    """预设人设字段校验异常。"""


@dataclass(frozen=True, slots=True)
class ChatPersonaState:
    """群组当前生效人设的结构化解析结果。"""

    mode: Literal["custom", "preset", "default"]
    prompt: str | None = None
    preset_id: int | None = None
    preset_name: str | None = None
    preset_description: str | None = None


def _valid_int_id(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _valid_non_empty_str(value: Any) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            return stripped
    return None


def resolve_chat_persona(chat: Any) -> ChatPersonaState:
    """解析群组当前人设状态：手动自定义优先，其次绑定的预设人设，否则系统默认。

    兼容 SQLAlchemy ORM 实例（含未预加载关系的实例）与测试替身（MagicMock 等）。
    """
    if chat is None:
        return ChatPersonaState(mode="default")

    custom_prompt = _valid_non_empty_str(getattr(chat, "system_prompt", None))
    if custom_prompt is not None:
        return ChatPersonaState(mode="custom", prompt=custom_prompt)

    preset_id = _valid_int_id(getattr(chat, "persona_preset_id", None))
    if preset_id is not None:
        orm_state = sa_inspect(chat, raiseerr=False)
        if isinstance(orm_state, InstanceState) and "persona_preset" in orm_state.unloaded:
            logger.warning(
                "群组 %s 绑定预设 %s 但 persona_preset 关联未预加载，已回退系统默认",
                getattr(chat, "chat_id", None),
                preset_id,
            )
            return ChatPersonaState(mode="default")
        preset = getattr(chat, "persona_preset", None)
        if preset is not None:
            preset_prompt = _valid_non_empty_str(getattr(preset, "prompt", None))
            preset_name = _valid_non_empty_str(getattr(preset, "name", None))
            if preset_prompt is not None and preset_name is not None:
                preset_desc = _valid_non_empty_str(getattr(preset, "description", None))
                return ChatPersonaState(
                    mode="preset",
                    prompt=preset_prompt,
                    preset_id=preset_id,
                    preset_name=preset_name,
                    preset_description=preset_desc,
                )
        logger.warning(
            "群组 %s 绑定的预设 %s 无效或已失效，已回退系统默认",
            getattr(chat, "chat_id", None),
            preset_id,
        )

    return ChatPersonaState(mode="default")


def resolve_effective_system_prompt(chat: Any) -> str | None:
    """获取群组当前实际生效的人设提示词正文（无自定义且无预设时返回 None）。"""
    return resolve_chat_persona(chat).prompt


def truncate_label(text: str, max_len: int = PERSONA_BTN_NAME_MAX_LEN) -> str:
    """按最大字符数截断按钮标签文本。"""
    if len(text) <= max_len:
        return text
    return f"{text[: max_len - 1]}…"


def format_persona_summary_label(chat: Any, locale: str | None = None) -> str:
    """格式化群组设置面板中的人设摘要标签。"""
    state = resolve_chat_persona(chat)
    if state.mode == "custom":
        return t("persona.summary.custom", locale)
    if state.mode == "preset" and state.preset_name:
        return t("persona.summary.preset", locale, name=state.preset_name)
    return t("persona.summary.default", locale)


def format_prompt_preview(
    prompt: str, max_len: int = PERSONA_PROMPT_PREVIEW_LEN, locale: str | None = None
) -> str:
    """格式化提示词预览文本，超长时附带总字数提示。"""
    raw = prompt.strip()
    if len(raw) <= max_len:
        return raw
    return t("persona.preview_truncated", locale, head=raw[:max_len], total=len(raw))


def validate_persona_name(raw: str | None, locale: str | None = None) -> str:
    """校验预设人设名称（单行非空，不超过 64 字符）。"""
    text = (raw or "").strip()
    if not text:
        raise PersonaValidationError(t("persona.err.name_empty", locale))
    if "\n" in text or "\r" in text:
        raise PersonaValidationError(t("persona.err.name_multiline", locale))
    if len(text) > PERSONA_NAME_MAX_LEN:
        raise PersonaValidationError(
            t("persona.err.name_too_long", locale, max_len=PERSONA_NAME_MAX_LEN)
        )
    return text


def validate_persona_description(raw: str | None, locale: str | None = None) -> str | None:
    """校验预设人设对外简介（允许为空，非空时单行且不超过 256 字符）。"""
    text = (raw or "").strip()
    if not text or text in ("无", "-", "none", "None"):
        return None
    normalized = " ".join(text.splitlines()).strip()
    if len(normalized) > PERSONA_DESC_MAX_LEN:
        raise PersonaValidationError(
            t("persona.err.desc_too_long", locale, max_len=PERSONA_DESC_MAX_LEN)
        )
    return normalized


def validate_persona_prompt(raw: str | None, locale: str | None = None) -> str:
    """校验预设人设提示词正文（非空，支持多行，不超过 4000 字符）。"""
    text = (raw or "").strip()
    if not text:
        raise PersonaValidationError(t("persona.err.prompt_empty", locale))
    if len(text) > PERSONA_PROMPT_MAX_LEN:
        raise PersonaValidationError(
            t("persona.err.prompt_too_long", locale, max_len=PERSONA_PROMPT_MAX_LEN)
        )
    return text
