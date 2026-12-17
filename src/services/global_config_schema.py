"""全局运行期配置不可变快照模型、输入解析校验与序列化工具。"""

import math
import re
from dataclasses import dataclass, fields
from typing import Any
from urllib.parse import urlparse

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


def _check_numeric_bounds(spec: ConfigSpec, num: int | float) -> None:
    if isinstance(num, float) and not math.isfinite(num):
        raise GlobalConfigValidationError("请输入有限数字")
    if spec.min_val is not None:
        if spec.min_exclusive and num <= spec.min_val:
            raise GlobalConfigValidationError(f"{spec.label}必须大于 {spec.min_val}")
        if not spec.min_exclusive and num < spec.min_val:
            raise GlobalConfigValidationError(f"{spec.label}不能小于 {spec.min_val}")
    if spec.max_val is not None and num > spec.max_val:
        raise GlobalConfigValidationError(f"{spec.label}不能大于 {spec.max_val}")


def _parse_url_value(spec: ConfigSpec, stripped: str, optional: bool) -> str | None:
    if optional and (not stripped or stripped in CLEAR_TOKENS):
        return None
    if any(ch.isspace() for ch in stripped):
        raise GlobalConfigValidationError(f"{spec.label}不能包含空白字符")
    parsed = urlparse(stripped)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise GlobalConfigValidationError(f"{spec.label}必须是合法的 http:// 或 https:// 地址")
    return stripped


def _parse_int_value(spec: ConfigSpec, stripped: str, optional: bool) -> int | None:
    if optional and (not stripped or stripped in CLEAR_TOKENS):
        return None
    try:
        val = int(stripped)
    except ValueError as exc:
        raise GlobalConfigValidationError(f"{spec.label}请输入有效整数") from exc
    _check_numeric_bounds(spec, val)
    return val


def _parse_float_value(spec: ConfigSpec, stripped: str) -> float:
    try:
        val = float(stripped)
    except ValueError as exc:
        raise GlobalConfigValidationError(f"{spec.label}请输入有效数字") from exc
    _check_numeric_bounds(spec, val)
    return val


def _parse_bool_value(spec: ConfigSpec, stripped: str) -> bool:
    low = stripped.lower()
    if low in ("1", "true", "yes", "on", "开", "开启"):
        return True
    if low in ("0", "false", "no", "off", "关", "关闭"):
        return False
    raise GlobalConfigValidationError(f"{spec.label}仅支持 true/false 或 开启/关闭")


def _parse_regex_value(spec: ConfigSpec, stripped: str) -> str | None:
    if not stripped or stripped in CLEAR_TOKENS:
        return None
    try:
        re.compile(stripped, re.IGNORECASE)
    except re.error as exc:
        raise GlobalConfigValidationError(f"正则表达式语法无效：{exc}") from exc
    return stripped


def _parse_string_value(spec: ConfigSpec, raw: str, stripped: str) -> Any:
    if spec.value_type == "choice":
        low = stripped.lower()
        if low not in spec.choices:
            raise GlobalConfigValidationError(f"{spec.label}仅支持：{', '.join(spec.choices)}")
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
        raise GlobalConfigValidationError(
            f"{spec.label}为必填项，不可清空；如需恢复默认请点击「恢复默认值」"
        )
    if not stripped and not spec.allow_empty_str:
        raise GlobalConfigValidationError(f"{spec.label}不能为空")
    return stripped


def parse_and_validate_config_input(spec: ConfigSpec, raw: str) -> Any:
    """将面板文本或字符串输入解析并校验为强类型目标值。"""
    stripped = raw.strip()
    vt = spec.value_type
    if vt == "bool":
        return _parse_bool_value(spec, stripped)
    if vt in ("int", "optional_int"):
        return _parse_int_value(spec, stripped, optional=(vt == "optional_int"))
    if vt == "float":
        return _parse_float_value(spec, stripped)
    if vt in ("url", "optional_url"):
        return _parse_url_value(spec, stripped, optional=(vt == "optional_url"))
    if vt == "optional_regex":
        return _parse_regex_value(spec, stripped)
    return _parse_string_value(spec, raw, stripped)


def validate_typed_config_value(spec: ConfigSpec, value: Any) -> Any:
    """校验已解析的强类型值是否符合元数据定义与边界约束。"""
    vt = spec.value_type
    if vt == "bool":
        if not isinstance(value, bool):
            raise GlobalConfigValidationError(f"{spec.label}必须为布尔值")
        return value
    if vt in ("int", "optional_int"):
        if value is None and vt == "optional_int":
            return None
        if not isinstance(value, int) or isinstance(value, bool):
            raise GlobalConfigValidationError(f"{spec.label}必须为整数")
        _check_numeric_bounds(spec, value)
        return value
    if vt == "float":
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise GlobalConfigValidationError(f"{spec.label}必须为数字")
        f_val = float(value)
        _check_numeric_bounds(spec, f_val)
        return f_val
    if value is None:
        if vt in ("optional_str", "optional_url", "optional_regex"):
            return None
        raise GlobalConfigValidationError(f"{spec.label}不能为空")
    if not isinstance(value, str):
        raise GlobalConfigValidationError(f"{spec.label}必须为字符串")
    if vt in ("url", "optional_url"):
        return _parse_url_value(spec, value.strip(), optional=(vt == "optional_url"))
    if vt == "optional_regex":
        return _parse_regex_value(spec, value.strip())
    if vt == "choice":
        low = value.strip().lower()
        if low not in spec.choices:
            raise GlobalConfigValidationError(f"{spec.label}仅支持：{', '.join(spec.choices)}")
        return low
    if vt == "multiline_str":
        return value
    cleaned = value.strip()
    if vt == "optional_str":
        return None if (not cleaned or cleaned in CLEAR_TOKENS) else cleaned
    if vt == "str" and not spec.allow_empty_str:
        if not cleaned:
            raise GlobalConfigValidationError(f"{spec.label}不能为空")
        if cleaned in CLEAR_TOKENS:
            raise GlobalConfigValidationError(
                f"{spec.label}为必填项，不可清空；如需恢复默认请点击「恢复默认值」"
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
