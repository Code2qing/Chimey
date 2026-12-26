"""LLM 运行时配置纯数据结构（原生多协议，模型名原样透传，不再拼接任何路由前缀）。"""

from dataclasses import dataclass, field

from src.services.billing import ModelPricing
from src.services.llm.types import DEFAULT_LLM_PROTOCOL, normalize_llm_protocol


def normalize_model_name(model: str, api_base: str | None = None) -> str:
    """规范化模型标识：仅去除首尾空白，完全保留厂商原生模型 ID（不再拼接 openai/ 等前缀）。"""
    _ = api_base
    return (model or "").strip()


def _require_model_key(model: str, label: str) -> str:
    """校验模型标识非空并返回去空白后的原生模型 ID。"""
    cleaned = normalize_model_name(model)
    if not cleaned:
        raise ValueError(f"{label}模型标识 (model) 不能为空")
    return cleaned


@dataclass(slots=True)
class ResolvedVisionConfig:
    """解析后的生效视觉配置（纯数据，不持有有状态服务实例）。"""

    mode: str  # 'direct' | 'adapter'
    model: str = ""
    api_key: str = ""
    api_base: str | None = None
    protocol: str = DEFAULT_LLM_PROTOCOL
    timeout: float = 30.0
    pricing: ModelPricing | None = None

    def __post_init__(self) -> None:
        self.protocol = normalize_llm_protocol(self.protocol)
        if self.mode == "adapter":
            self.model = _require_model_key(self.model, "视觉")
        elif self.model:
            self.model = normalize_model_name(self.model)


@dataclass(slots=True)
class ResolvedScorerConfig:
    """解析后的打分模型配置（主动交互决策模型）。"""

    model: str
    api_key: str = ""
    api_base: str | None = None
    protocol: str = DEFAULT_LLM_PROTOCOL
    reasoning_effort: str | None = None
    is_custom: bool = False
    pricing: ModelPricing = field(default_factory=ModelPricing)

    def __post_init__(self) -> None:
        self.protocol = normalize_llm_protocol(self.protocol)
        self.model = _require_model_key(self.model, "打分")


@dataclass(slots=True)
class ResolvedMemoryModelConfig:
    """解析后的用户记忆提炼模型配置（可选独立槽位，缺省回退打分模型 → 主模型）。"""

    model: str
    api_key: str = ""
    api_base: str | None = None
    protocol: str = DEFAULT_LLM_PROTOCOL
    reasoning_effort: str | None = None
    is_custom: bool = False
    pricing: ModelPricing = field(default_factory=ModelPricing)

    def __post_init__(self) -> None:
        self.protocol = normalize_llm_protocol(self.protocol)
        self.model = _require_model_key(self.model, "记忆提炼")


@dataclass(slots=True)
class ResolvedLLMConfig:
    """解析后的群组完整 LLM 运行时配置。"""

    model: str
    api_key: str = ""
    api_base: str | None = None
    protocol: str = DEFAULT_LLM_PROTOCOL
    reasoning_effort: str | None = None
    is_custom: bool = False
    supports_vision: bool = False
    pricing: ModelPricing = field(default_factory=ModelPricing)
    vision: ResolvedVisionConfig | None = None
    scorer: ResolvedScorerConfig | None = None
    memory: ResolvedMemoryModelConfig | None = None

    def __post_init__(self) -> None:
        self.protocol = normalize_llm_protocol(self.protocol)
        self.model = _require_model_key(self.model, "主")

    @property
    def effective_scorer(self) -> ResolvedScorerConfig:
        """获取生效的打分模型配置；未单独指定时继承主模型配置。"""
        if self.scorer is not None:
            return self.scorer
        return ResolvedScorerConfig(
            model=self.model,
            api_key=self.api_key,
            api_base=self.api_base,
            protocol=self.protocol,
            reasoning_effort=self.reasoning_effort,
            is_custom=False,
            pricing=self.pricing,
        )

    @property
    def effective_memory(self) -> ResolvedMemoryModelConfig:
        """获取生效的后台记忆提炼模型配置；未指定时依次回退打分模型 → 主模型。"""
        if self.memory is not None:
            return self.memory
        scorer_cfg = self.effective_scorer
        return ResolvedMemoryModelConfig(
            model=scorer_cfg.model,
            api_key=scorer_cfg.api_key,
            api_base=scorer_cfg.api_base,
            protocol=scorer_cfg.protocol,
            reasoning_effort=scorer_cfg.reasoning_effort,
            is_custom=False,
            pricing=scorer_cfg.pricing,
        )
