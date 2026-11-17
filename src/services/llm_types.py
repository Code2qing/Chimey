"""LLM 运行时配置纯数据结构与模型名称前缀规范化单一真源模块。"""

from dataclasses import dataclass, field

from src.services.billing import ModelPricing


def normalize_model_name(model: str, api_base: str | None = None) -> str:
    """为未显式带 provider 前缀的模型名称自动补全 LiteLLM 路由前缀。"""
    cleaned = (model or "").strip()
    if not cleaned or "/" in cleaned:
        return cleaned
    if api_base:
        return f"openai/{cleaned}"
    if cleaned.startswith("gemini"):
        return f"gemini/{cleaned}"
    if cleaned.startswith("claude"):
        return f"anthropic/{cleaned}"
    return cleaned


def _require_normalized_model(model: str, api_base: str | None, label: str) -> str:
    """校验模型标识非空并完成 LiteLLM 前缀规范化。"""
    norm = normalize_model_name(model, api_base)
    if not norm:
        raise ValueError(f"{label}模型标识 (model) 不能为空")
    return norm


@dataclass(slots=True)
class ResolvedVisionConfig:
    """解析后的生效视觉配置（纯数据，不持有有状态服务实例）。"""

    mode: str  # 'direct' | 'adapter'
    model: str = ""
    api_key: str = ""
    api_base: str | None = None
    timeout: float = 30.0
    pricing: ModelPricing | None = None

    def __post_init__(self) -> None:
        if self.mode == "adapter":
            self.model = _require_normalized_model(self.model, self.api_base, "视觉")
        elif self.model:
            self.model = normalize_model_name(self.model, self.api_base)


@dataclass(slots=True)
class ResolvedScorerConfig:
    """解析后的打分模型配置（主动交互决策模型）。"""

    model: str
    api_key: str = ""
    api_base: str | None = None
    reasoning_effort: str | None = None
    is_custom: bool = False
    pricing: ModelPricing = field(default_factory=ModelPricing)

    def __post_init__(self) -> None:
        self.model = _require_normalized_model(self.model, self.api_base, "打分")


@dataclass(slots=True)
class ResolvedLLMConfig:
    """解析后的群组完整 LLM 运行时配置。"""

    model: str
    api_key: str = ""
    api_base: str | None = None
    reasoning_effort: str | None = None
    is_custom: bool = False
    supports_vision: bool = False
    pricing: ModelPricing = field(default_factory=ModelPricing)
    vision: ResolvedVisionConfig | None = None
    scorer: ResolvedScorerConfig | None = None

    def __post_init__(self) -> None:
        self.model = _require_normalized_model(self.model, self.api_base, "主")

    @property
    def effective_scorer(self) -> ResolvedScorerConfig:
        """获取生效的打分模型配置；未单独指定时继承主模型配置。"""
        if self.scorer is not None:
            return self.scorer
        return ResolvedScorerConfig(
            model=self.model,
            api_key=self.api_key,
            api_base=self.api_base,
            reasoning_effort=self.reasoning_effort,
            is_custom=False,
            pricing=self.pricing,
        )
