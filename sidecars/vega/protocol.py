"""Vega (vegaml) <-> TypeSafe Jev `/v1/systemone` 协议转换与公共常量。"""

import os
from typing import Any

DEFAULT_MODEL_NAME = "vega-stage1"
STAGE1_QUESTION_ID = "intent"

PRESET_BACKBONE_NAMES: dict[str, str] = {
    "0.8b": "Qwen3.5-0.8B",
    "08b": "Qwen3.5-0.8B",
    "4b": "Qwen3.5-4B",
    "gemma-1b": "gemma-3-1b-it",
}

STAGE1_UTILITY_QUESTIONS: dict[str, dict[str, Any]] = {
    STAGE1_QUESTION_ID: {
        "type": "choice",
        "instructions": "判断群聊最新这条消息是否是在提问、求助或打听群内过往信息。",
        "criteria": {
            "chat": (
                "普通日常闲聊、情绪感叹、吐槽、附和、陈述个人状态，"
                "或明显已有他人在一对一对话无需AI插话"
            ),
            "utility": (
                "明确的提问、技术或生活求助、故障排查，"
                "或询问和寻找群聊过去讨论过的历史事实与资源链接"
            ),
        },
    }
}

_VEGA_EXT_FIELDS: tuple[tuple[str, str], ...] = (
    ("confidence", "x_answer_confidence"),
    ("route", "x_vega_route"),
    ("abstain", "x_vega_abstain"),
    ("outbound", "x_vega_outbound"),
    ("readout", "x_vega_readout"),
    ("prediction_set", "x_vega_prediction_set"),
)


def parse_optional_positive_int(raw: str | int | None, name: str) -> int | None:
    """解析可选正整数配置（空值返回 None，非法值抛出 ValueError）。"""
    if raw is None:
        return None
    if isinstance(raw, int) and not isinstance(raw, bool):
        if raw <= 0:
            raise ValueError(f"{name} 必须为正整数，收到: {raw}")
        return raw
    text = str(raw).strip()
    if not text:
        return None
    val = int(text)
    if val <= 0:
        raise ValueError(f"{name} 必须为正整数，收到: {val}")
    return val


def validate_model_backbone(model: str | None, backbone: str | None) -> None:
    """在拉取权重前拦截内置预设 `--model`/`VEGA_MODEL` 与 `--backbone`/`VEGA_BACKBONE` 的冲突。"""
    if not model or not backbone:
        return
    model_key = model.strip().lower()
    expected_name = PRESET_BACKBONE_NAMES.get(model_key)
    if expected_name is None:
        return
    backbone_name = os.path.basename(backbone.strip().rstrip("/"))
    if backbone_name != expected_name:
        raise ValueError(
            f"model={model!r} 对应的端口底座名为 {expected_name!r}，但 backbone={backbone!r} "
            f"的末级名为 {backbone_name!r}，两者冲突。切换内置规格请只传 model，"
            f"使用本地/镜像底座请确保目录或仓库末级名为 {expected_name!r}。"
        )


def build_load_kwargs(
    *,
    backbone: str | None = None,
    device: str | None = None,
    threads: str | int | None = None,
    quantize: str | None = None,
    max_len: str | int | None = None,
) -> dict[str, Any]:
    """构造传递给 `vegaml.load` / `vegaml.load_policy` 的干净参数字典。"""
    kwargs: dict[str, Any] = {}
    if backbone and backbone.strip():
        kwargs["backbone"] = backbone.strip()
    if device and device.strip():
        kwargs["device"] = device.strip()
    parsed_threads = parse_optional_positive_int(threads, "threads")
    if parsed_threads is not None:
        kwargs["threads"] = parsed_threads
    if quantize and quantize.strip():
        kwargs["quantize"] = quantize.strip()
    parsed_max_len = parse_optional_positive_int(max_len, "max_len")
    if parsed_max_len is not None:
        kwargs["max_len"] = parsed_max_len
    return kwargs


def jev_choice_confidence(probs: dict[str, float]) -> float:
    """按 TypeSafe Jev 规范将分布转换为归一化置信度 `(n * p_max - 1) / (n - 1)`。"""
    n = len(probs)
    if n == 0:
        return 0.0
    if n == 1:
        return 1.0
    p_max = max(float(v) for v in probs.values())
    score = (n * p_max - 1.0) / (n - 1.0)
    return round(max(0.0, min(1.0, score)), 6)


def _extract_probs(raw_ans: dict[str, Any]) -> dict[str, float]:
    raw_probs = raw_ans.get("probs")
    if not isinstance(raw_probs, dict):
        raw_probs = raw_ans.get("probabilities")
    if not isinstance(raw_probs, dict):
        return {}
    return {str(k): round(float(v), 6) for k, v in raw_probs.items()}


def _attach_vega_extensions(item: dict[str, Any], raw_ans: dict[str, Any]) -> None:
    for src_key, dst_key in _VEGA_EXT_FIELDS:
        if src_key in raw_ans and raw_ans[src_key] is not None:
            item[dst_key] = raw_ans[src_key]


def format_system_one_answer(
    raw_ans: dict[str, Any],
    req_question: dict[str, Any] | None,
    *,
    strict: bool,
) -> dict[str, Any]:
    """将单条 vegaml 回答对象映射为标准 TypeSafe `/v1/systemone` 回答结构。"""
    qtype = str((req_question or {}).get("type") or raw_ans.get("type") or "choice")
    probs = _extract_probs(raw_ans)
    conf = jev_choice_confidence(probs)

    if qtype == "choice":
        item: dict[str, Any] = {
            "type": "choice",
            "choice": raw_ans.get("choice"),
            "confidence": conf,
            "probabilities": probs,
        }
    elif qtype == "score":
        item = {
            "type": "score",
            "score": raw_ans.get("score"),
            "confidence": conf,
            "probabilities": probs,
        }
    elif qtype == "noul":
        item = {
            "type": "noul",
            "noul": round(float(probs.get("true", raw_ans.get("boolean", 0.0))), 6),
            "probabilities": probs,
        }
        if not strict:
            item["confidence"] = conf
    else:
        item = {
            "type": qtype,
            "boolean": round(float(probs.get("true", raw_ans.get("boolean", 0.0))), 6),
            "choice": raw_ans.get("choice"),
            "confidence": conf,
            "probabilities": probs,
        }

    if not strict:
        _attach_vega_extensions(item, raw_ans)
    return item


def format_system_one_response(
    raw_result: dict[str, Any],
    req_questions: dict[str, dict[str, Any]],
    model_name: str,
    *,
    strict: bool,
) -> dict[str, Any]:
    """将 `vegaml` `decide()` 结果格式化为 `/v1/systemone` 完整响应体。"""
    raw_answers = raw_result.get("answers") or {}
    formatted: dict[str, Any] = {}
    for qid, ans in raw_answers.items():
        if isinstance(ans, dict):
            formatted[qid] = format_system_one_answer(ans, req_questions.get(qid), strict=strict)
        else:
            formatted[qid] = ans

    input_tokens = int(raw_result.get("n_tokens") or 0)
    return {
        "model": model_name or DEFAULT_MODEL_NAME,
        "answers": formatted,
        "usage": {
            "input_tokens": input_tokens,
            "output_tokens": 0,
        },
    }


def is_utility_triggered(ans: dict[str, Any], threshold: float) -> bool:
    """与 MemoFlow `parse_system_one_response` 保持一致的触发判定（兼容原始结果与格式化扩展字段）。"""
    abstain = ans.get("x_vega_abstain") if "x_vega_abstain" in ans else ans.get("abstain")
    outbound = ans.get("x_vega_outbound") if "x_vega_outbound" in ans else ans.get("outbound")
    if abstain is True or outbound is True:
        return False
    choice = str(ans.get("choice") or "chat").strip()
    route = ans.get("x_vega_route") if "x_vega_route" in ans else ans.get("route")
    if route == "auto":
        return choice == "utility"
    probs = _extract_probs(ans)
    return choice == "utility" and probs.get("utility", 0.0) >= threshold
