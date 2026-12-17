"""Stage 1 外部 System-One 语义评估客户端（兼容 Vega Sidecar 与标准 TypeSafe Jev `/v1/systemone` 协议）。"""

import logging
import time
from dataclasses import dataclass
from typing import Any

import httpx

from src.services.global_config import get_global_config
from src.services.llm.base import build_http_timeout

logger = logging.getLogger("chimey.proactive.system_one")

STAGE1_QUESTION_ID = "intent"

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


@dataclass(slots=True)
class SystemOneDecision:
    """System-One 语义评估结果（归一化为统一概率口径，不依赖跨引擎差异化的 confidence 字段）。"""

    matched: bool
    choice: str
    utility_prob: float
    route: str | None = None
    abstain: bool | None = None
    outbound: bool | None = None
    latency_ms: float | None = None


def normalize_system_one_endpoint(raw_url: str) -> str:
    """将配置的基础 URL 规范化为标准 `/v1/systemone` 端点地址。"""
    base = raw_url.strip().rstrip("/")
    if base.endswith("/v1/systemone"):
        return base
    if base.endswith("/v1"):
        return f"{base}/systemone"
    return f"{base}/v1/systemone"


def build_stage1_state(
    speaker: str,
    text: str,
    recent_messages: list[str] | None = None,
) -> str:
    """构造传给 System-One 的简洁上下文文本，避免复杂嵌套 JSON 导致小模型退化。"""
    cleaned_recent = [m.strip() for m in (recent_messages or []) if m and m.strip()]
    target_line = f"{speaker}: {text.strip()}"
    if not cleaned_recent:
        return target_line
    context_block = "\n".join(cleaned_recent)
    return f"[最近上文]\n{context_block}\n[待判断消息]\n{target_line}"


def _extract_optional_bool(ans: dict[str, Any], *keys: str) -> bool | None:
    for key in keys:
        val = ans.get(key)
        if isinstance(val, bool):
            return val
    return None


def _extract_optional_str(ans: dict[str, Any], *keys: str) -> str | None:
    for key in keys:
        val = ans.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def parse_system_one_response(
    data: dict[str, Any],
    threshold: float,
) -> SystemOneDecision | None:
    """解析 `/v1/systemone` 响应（`auto` 直通；`review` 与零样本按 `threshold` 卡线交由 Stage 3 把关）。"""
    if not isinstance(data, dict):
        return None
    answers = data.get("answers")
    if not isinstance(answers, dict):
        return None
    ans = answers.get(STAGE1_QUESTION_ID)
    if not isinstance(ans, dict):
        return None

    choice = str(ans.get("choice") or "chat").strip()
    probs = ans.get("probabilities")
    raw_utility_prob = probs.get("utility", 0.0) if isinstance(probs, dict) else 0.0
    try:
        utility_prob = float(raw_utility_prob)
    except (TypeError, ValueError):
        utility_prob = 0.0

    abstain = _extract_optional_bool(ans, "x_vega_abstain", "abstain")
    outbound = _extract_optional_bool(ans, "x_vega_outbound", "outbound")
    route = _extract_optional_str(ans, "x_vega_route", "route")

    if abstain is True or outbound is True:
        matched = False
    elif route == "auto":
        matched = choice == "utility"
    else:
        matched = choice == "utility" and utility_prob >= threshold

    return SystemOneDecision(
        matched=matched,
        choice=choice,
        utility_prob=utility_prob,
        route=route,
        abstain=abstain,
        outbound=outbound,
    )


class SystemOneClient:
    """异步 `/v1/systemone` HTTP 客户端（兼容 Vega Sidecar / TypeSafe Jev）。"""

    def __init__(
        self,
        enabled: bool | None = None,
        endpoint_url: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
        timeout: float | None = None,
        threshold: float | None = None,
    ) -> None:
        self._enabled_override = None if enabled is None else bool(enabled)
        self._endpoint_url_override = endpoint_url
        self._api_key_override = api_key
        self._model_override = model
        self._timeout_override = None if timeout is None else float(timeout)
        self._threshold_override = None if threshold is None else float(threshold)

    @property
    def enabled(self) -> bool:
        if self._enabled_override is not None:
            return self._enabled_override
        return get_global_config().proactive_stage1_systemone_enabled

    @property
    def endpoint_url(self) -> str | None:
        if self._endpoint_url_override is not None:
            return self._endpoint_url_override
        return get_global_config().proactive_stage1_systemone_url

    @property
    def api_key(self) -> str | None:
        if self._api_key_override is not None:
            return self._api_key_override
        return get_global_config().proactive_stage1_systemone_api_key

    @property
    def model(self) -> str:
        val = (
            self._model_override
            if self._model_override is not None
            else get_global_config().proactive_stage1_systemone_model
        )
        return val or "vega-stage1"

    @property
    def timeout(self) -> float:
        if self._timeout_override is not None:
            return self._timeout_override
        return get_global_config().proactive_stage1_systemone_timeout

    @property
    def threshold(self) -> float:
        if self._threshold_override is not None:
            return self._threshold_override
        return get_global_config().proactive_stage1_systemone_threshold

    @property
    def is_configured(self) -> bool:
        return bool(self.enabled and self.endpoint_url and self.endpoint_url.strip())

    def _build_headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key and self.api_key.strip():
            headers["Authorization"] = f"Bearer {self.api_key.strip()}"
        return headers

    async def evaluate_utility(
        self,
        speaker: str,
        text: str,
        recent_messages: list[str] | None = None,
    ) -> SystemOneDecision | None:
        """调用 `/v1/systemone` 评估消息是否属于需要介入的实用求助。"""
        if not self.is_configured or not self.endpoint_url:
            return None
        endpoint = normalize_system_one_endpoint(self.endpoint_url)
        payload = {
            "model": self.model,
            "state": build_stage1_state(speaker, text, recent_messages),
            "questions": STAGE1_UTILITY_QUESTIONS,
        }
        start_t = time.perf_counter()
        try:
            async with httpx.AsyncClient(timeout=build_http_timeout(self.timeout)) as client:
                resp = await client.post(endpoint, json=payload, headers=self._build_headers())
                resp.raise_for_status()
                data = resp.json()
        except Exception as exc:
            logger.warning("Stage 1 System-One 调用失败 (%s): %s", endpoint, exc)
            return None

        latency_ms = round((time.perf_counter() - start_t) * 1000, 1)
        decision = parse_system_one_response(data, self.threshold)
        if decision is None:
            logger.warning("Stage 1 System-One 响应缺少有效 intent 字段 (%s): keys=%s", endpoint, list(data.keys()) if isinstance(data, dict) else type(data).__name__)
            return None
        decision.latency_ms = latency_ms
        logger.info(
            "Stage 1 System-One 响应 (latency=%.1fms, matched=%s, choice=%s, p=%.3f, route=%s, abstain=%s, outbound=%s)",
            latency_ms,
            decision.matched,
            decision.choice,
            decision.utility_prob,
            decision.route,
            decision.abstain,
            decision.outbound,
        )
        return decision
