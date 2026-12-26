"""全局运行期配置不可变快照模型、输入解析校验与序列化工具。"""

import math
import re
from dataclasses import dataclass, fields
from typing import Any
from urllib.parse import urlparse

from src.i18n import t
from src.services.global_config_i18n import get_spec_label
from src.services.global_config_specs import (
    DEFAULT_AGENT_MAX_ITERATIONS,
    DEFAULT_CHUNKER_SINGLE_MESSAGE_MAX_LENGTH,
    GLOBAL_CONFIG_CATEGORIES,
    GLOBAL_CONFIG_SPECS,
    MAX_AGENT_MAX_ITERATIONS,
    MIN_AGENT_MAX_ITERATIONS,
    ConfigCategoryMeta,
    ConfigSpec,
    ValueType,
    get_specs_by_category,
)

CLEAR_TOKENS = frozenset({"-", "无", "none", "None", "NONE"})

__all__ = [
    "CLEAR_TOKENS",
    "DEFAULT_AGENT_MAX_ITERATIONS",
    "DEFAULT_CHUNKER_SINGLE_MESSAGE_MAX_LENGTH",
    "GLOBAL_CONFIG_CATEGORIES",
    "GLOBAL_CONFIG_SPECS",
    "MAX_AGENT_MAX_ITERATIONS",
    "MIN_AGENT_MAX_ITERATIONS",
    "ConfigCategoryMeta",
    "ConfigSpec",
    "GlobalConfigSnapshot",
    "GlobalConfigValidationError",
    "ValueType",
    "deserialize_config_value",
    "get_specs_by_category",
    "normalize_chat_max_iterations",
    "parse_and_validate_config_input",
    "serialize_config_value",
    "validate_typed_config_value",
]


def normalize_chat_max_iterations(raw: Any) -> int | None:
    """将按群或按次传入的最大迭代轮数规范化为有效区间整数，非法或未设置返回 None。"""
    if isinstance(raw, int) and not isinstance(raw, bool):
        if MIN_AGENT_MAX_ITERATIONS <= raw <= MAX_AGENT_MAX_ITERATIONS:
            return raw
    return None


class GlobalConfigValidationError(ValueError):
    """全局配置项输入解析、边界校验或加密依赖失败异常。"""


@dataclass(frozen=True, slots=True)
class GlobalConfigSnapshot:
    """进程内不可变全局运行期配置快照（字段与 GLOBAL_CONFIG_SPECS 严格一一对应）。"""

    # 基础与问答
    default_language: str = "auto"
    inactive_prompt_admin_username: str | None = None
    llm_max_iterations: int = DEFAULT_AGENT_MAX_ITERATIONS
    usage_footer_mode: str = "auto"
    # 向量与检索
    embedding_enabled: bool = False
    embedding_model: str | None = None
    embedding_api_base: str | None = None
    embedding_api_key: str = ""
    embedding_query_instruction: str = ""
    embedding_recent_days: int | None = 90
    rerank_enabled: bool = False
    rerank_model: str | None = None
    rerank_api_base: str | None = None
    rerank_api_key: str = ""
    # 网络搜索
    web_search_enabled: bool = True
    web_search_provider: str = "auto"
    tavily_api_key: str | None = None
    web_search_max_results: int = 5
    web_search_timeout: float = 8.0
    web_search_content_max_length: int = 500
    # 主动发言引擎
    proactive_rejection_cooldown_seconds: int = 300
    proactive_generation_failure_cooldown_seconds: int = 300
    proactive_utility_keywords_regex: str | None = None
    proactive_stage1_context_window: int = 4
    proactive_stage1_max_text_length: int = 100
    proactive_stream_max_age_seconds: float = 120.0
    proactive_stage1_systemone_enabled: bool = False
    proactive_stage1_systemone_url: str | None = None
    proactive_stage1_systemone_api_key: str | None = None
    proactive_stage1_systemone_model: str = "vega-stage1"
    proactive_stage1_systemone_timeout: float = 5.0
    proactive_stage1_systemone_threshold: float = 0.6
    # LLM、视觉与 TTS 参数
    llm_timeout: float = 120.0
    vision_max_dimension: int = 1280
    vision_jpeg_quality: int = 85
    vision_timeout: float = 30.0
    tts_timeout: float = 25.0
    # 流水线运维
    redis_stream_retention_days: int = 3
    stream_pending_sweep_seconds: float = 60.0
    chunker_single_message_max_length: int = DEFAULT_CHUNKER_SINGLE_MESSAGE_MAX_LENGTH
    # 用户记忆
    user_memory_status_ttl_days: int = 30
    user_memory_min_confidence: float = 0.75
    user_memory_extract_batch_max_chars: int = 2500
    user_memory_worker_interval_seconds: float = 60.0


def _check_numeric_bounds(
    spec: ConfigSpec, num: int | float, *, locale: str | None = None
) -> None:
    label = get_spec_label(spec, locale)
    if isinstance(num, float) and not math.isfinite(num):
        raise GlobalConfigValidationError(t("gcfg.val_err.finite", locale))
    if spec.min_val is not None:
        if spec.min_exclusive and num <= spec.min_val:
            raise GlobalConfigValidationError(
                t("gcfg.val_err.gt", locale, label=label, val=spec.min_val)
            )
        if not spec.min_exclusive and num < spec.min_val:
            raise GlobalConfigValidationError(
                t("gcfg.val_err.gte", locale, label=label, val=spec.min_val)
            )
    if spec.max_val is not None and num > spec.max_val:
        raise GlobalConfigValidationError(
            t("gcfg.val_err.lte", locale, label=label, val=spec.max_val)
        )


def _parse_url_value(
    spec: ConfigSpec, stripped: str, optional: bool, *, locale: str | None = None
) -> str | None:
    if optional and (not stripped or stripped in CLEAR_TOKENS):
        return None
    label = get_spec_label(spec, locale)
    if any(ch.isspace() for ch in stripped):
        raise GlobalConfigValidationError(t("gcfg.val_err.no_space", locale, label=label))
    parsed = urlparse(stripped)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise GlobalConfigValidationError(t("gcfg.val_err.url", locale, label=label))
    return stripped


def _parse_int_value(
    spec: ConfigSpec, stripped: str, optional: bool, *, locale: str | None = None
) -> int | None:
    if optional and (not stripped or stripped in CLEAR_TOKENS):
        return None
    label = get_spec_label(spec, locale)
    try:
        val = int(stripped)
    except ValueError as exc:
        raise GlobalConfigValidationError(t("gcfg.val_err.int", locale, label=label)) from exc
    _check_numeric_bounds(spec, val, locale=locale)
    return val


def _parse_float_value(
    spec: ConfigSpec, stripped: str, *, locale: str | None = None
) -> float:
    label = get_spec_label(spec, locale)
    try:
        val = float(stripped)
    except ValueError as exc:
        raise GlobalConfigValidationError(t("gcfg.val_err.float", locale, label=label)) from exc
    _check_numeric_bounds(spec, val, locale=locale)
    return val


def _parse_bool_value(
    spec: ConfigSpec, stripped: str, *, locale: str | None = None
) -> bool:
    low = stripped.lower()
    if low in ("1", "true", "yes", "on", "开", "开启"):
        return True
    if low in ("0", "false", "no", "off", "关", "关闭"):
        return False
    label = get_spec_label(spec, locale)
    raise GlobalConfigValidationError(t("gcfg.val_err.bool", locale, label=label))


def _parse_regex_value(
    spec: ConfigSpec, stripped: str, *, locale: str | None = None
) -> str | None:
    if not stripped or stripped in CLEAR_TOKENS:
        return None
    try:
        re.compile(stripped, re.IGNORECASE)
    except re.error as exc:
        raise GlobalConfigValidationError(t("gcfg.val_err.regex", locale, err=exc)) from exc
    return stripped


def _parse_string_value(
    spec: ConfigSpec, raw: str, stripped: str, *, locale: str | None = None
) -> Any:
    label = get_spec_label(spec, locale)
    if spec.value_type == "choice":
        low = stripped.lower()
        if low not in spec.choices:
            raise GlobalConfigValidationError(
                t("gcfg.val_err.choice", locale, label=label, choices=", ".join(spec.choices))
            )
        return low
    if spec.value_type == "multiline_str":
        if not stripped or stripped in CLEAR_TOKENS:
            return ""
        return raw.replace("\\n", "\n")
    if spec.value_type == "optional_str":
        return None if (not stripped or stripped in CLEAR_TOKENS) else stripped
    if stripped in CLEAR_TOKENS:
        if spec.allow_empty_str:
            return ""
        raise GlobalConfigValidationError(t("gcfg.val_err.required_clear", locale, label=label))
    if not stripped and not spec.allow_empty_str:
        raise GlobalConfigValidationError(t("gcfg.val_err.required_empty", locale, label=label))
    return stripped


def parse_and_validate_config_input(
    spec: ConfigSpec, raw: str, *, locale: str | None = None
) -> Any:
    """将面板文本或字符串输入解析并校验为强类型目标值。"""
    stripped = raw.strip()
    vt = spec.value_type
    if vt == "bool":
        return _parse_bool_value(spec, stripped, locale=locale)
    if vt in ("int", "optional_int"):
        return _parse_int_value(spec, stripped, optional=(vt == "optional_int"), locale=locale)
    if vt == "float":
        return _parse_float_value(spec, stripped, locale=locale)
    if vt in ("url", "optional_url"):
        return _parse_url_value(spec, stripped, optional=(vt == "optional_url"), locale=locale)
    if vt == "optional_regex":
        return _parse_regex_value(spec, stripped, locale=locale)
    return _parse_string_value(spec, raw, stripped, locale=locale)


def validate_typed_config_value(
    spec: ConfigSpec, value: Any, *, locale: str | None = None
) -> Any:
    """校验已解析的强类型值是否符合元数据定义与边界约束。"""
    vt = spec.value_type
    label = get_spec_label(spec, locale)
    if vt == "bool":
        if not isinstance(value, bool):
            raise GlobalConfigValidationError(t("gcfg.val_err.type_bool", locale, label=label))
        return value
    if vt in ("int", "optional_int"):
        if value is None and vt == "optional_int":
            return None
        if not isinstance(value, int) or isinstance(value, bool):
            raise GlobalConfigValidationError(t("gcfg.val_err.type_int", locale, label=label))
        _check_numeric_bounds(spec, value, locale=locale)
        return value
    if vt == "float":
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise GlobalConfigValidationError(t("gcfg.val_err.type_float", locale, label=label))
        f_val = float(value)
        _check_numeric_bounds(spec, f_val, locale=locale)
        return f_val
    if value is None:
        if vt in ("optional_str", "optional_url", "optional_regex"):
            return None
        raise GlobalConfigValidationError(t("gcfg.val_err.required_empty", locale, label=label))
    if not isinstance(value, str):
        raise GlobalConfigValidationError(t("gcfg.val_err.type_str", locale, label=label))
    if vt in ("url", "optional_url"):
        return _parse_url_value(
            spec, value.strip(), optional=(vt == "optional_url"), locale=locale
        )
    if vt == "optional_regex":
        return _parse_regex_value(spec, value.strip(), locale=locale)
    if vt == "choice":
        low = value.strip().lower()
        if low not in spec.choices:
            raise GlobalConfigValidationError(
                t("gcfg.val_err.choice", locale, label=label, choices=", ".join(spec.choices))
            )
        return low
    if vt == "multiline_str":
        return value
    cleaned = value.strip()
    if vt == "optional_str":
        return None if (not cleaned or cleaned in CLEAR_TOKENS) else cleaned
    if vt == "str" and not spec.allow_empty_str:
        if not cleaned:
            raise GlobalConfigValidationError(
                t("gcfg.val_err.required_empty", locale, label=label)
            )
        if cleaned in CLEAR_TOKENS:
            raise GlobalConfigValidationError(
                t("gcfg.val_err.required_clear", locale, label=label)
            )
    return cleaned


def serialize_config_value(spec: ConfigSpec, value: Any) -> str | None:
    """将强类型值序列化为落库文本（None 保留为 NULL）。"""
    if value is None:
        return None
    if spec.value_type == "bool":
        return "true" if value else "false"
    return str(value)


def deserialize_config_value(spec: ConfigSpec, raw: str | None) -> Any:
    """从数据库明文值反序列化为强类型值；NULL 回退至 None 或默认值。"""
    if raw is None:
        if spec.value_type in ("optional_str", "optional_url", "optional_regex", "optional_int"):
            return None
        return "" if spec.allow_empty_str else spec.default
    if spec.value_type == "multiline_str":
        return raw
    if spec.value_type == "str" and raw == "" and spec.allow_empty_str:
        return ""
    return parse_and_validate_config_input(spec, raw)


# 启动期一致性断言：确保 Snapshot 字段集合与 GLOBAL_CONFIG_SPECS 键集合完全吻合
_SNAPSHOT_FIELD_NAMES = frozenset(f.name for f in fields(GlobalConfigSnapshot))
assert _SNAPSHOT_FIELD_NAMES == frozenset(GLOBAL_CONFIG_SPECS.keys()), (
    "GlobalConfigSnapshot 字段与 GLOBAL_CONFIG_SPECS 不一致"
)
