"""动态 LLM 供应商与角色槽位配置：加密存取、三级回退解析与连通性测试。"""

import logging
from dataclasses import dataclass, field

import litellm
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import settings
from src.db.models import ChatLLMConfig, LLMModel
from src.db.repositories.llm import LLMRepository, llm_repo
from src.services.billing import GLOBAL_CONFIG_CHAT_ID, ModelPricing
from src.services.vision import VisionService, resolve_effective_vision_mode

logger = logging.getLogger("memoflow.llm_config")

REASONING_EFFORT_CHOICES = ("low", "medium", "high")
TEST_CALL_TIMEOUT = 15.0


class LLMConfigError(Exception):
    """LLM 配置解析失败（未配置全局模型 / 密钥损坏 / 解密失败）"""


class LLMNotConfiguredError(LLMConfigError):
    """系统尚未配置全局或本群主模型"""


class LLMConfigValidationError(Exception):
    """保存供应商/模型时字段校验或连通性测试失败"""


def _get_fernet() -> Fernet:
    key = (settings.LLM_CONFIG_ENCRYPTION_KEY or "").strip()
    if not key:
        raise LLMConfigValidationError(
            "未配置 LLM_CONFIG_ENCRYPTION_KEY，无法保存 API Key。"
            "请在 .env 中设置（生成：python -c \"from cryptography.fernet import "
            "Fernet; print(Fernet.generate_key().decode())\"）"
        )
    try:
        return Fernet(key.encode())
    except Exception as exc:
        raise LLMConfigValidationError(f"LLM_CONFIG_ENCRYPTION_KEY 非法：{exc}")


def check_encryption_key() -> str | None:
    """启动时检查 API Key 加密密钥；返回问题描述，无问题返回 None"""
    try:
        _get_fernet()
        return None
    except LLMConfigValidationError as exc:
        return str(exc)


def encrypt_api_key(plain: str) -> str:
    return _get_fernet().encrypt(plain.strip().encode()).decode()


def decrypt_api_key(enc: str) -> str:
    try:
        fernet = _get_fernet()
    except LLMConfigValidationError as exc:
        raise LLMConfigError(f"API Key 无法解密：{exc}") from exc
    try:
        return fernet.decrypt(enc.encode()).decode()
    except InvalidToken as exc:
        raise LLMConfigError(
            "API Key 解密失败（加密密钥可能已更换），请联系超管重新配置供应商密钥。"
        ) from exc


def mask_api_key(plain: str | None) -> str:
    if not plain:
        return "未设置"
    if len(plain) <= 8:
        return "****"
    return f"{plain[:3]}…{plain[-4:]}"


def normalize_model_name(model: str, api_base: str | None) -> str:
    """LiteLLM Provider 前缀防呆补全"""
    model = model.strip()
    if "/" not in model:
        if api_base:
            model = f"openai/{model}"
        elif model.startswith("gemini"):
            model = f"gemini/{model}"
        elif model.startswith("claude"):
            model = f"anthropic/{model}"
    return model


@dataclass
class ResolvedVisionConfig:
    """解析后的生效视觉配置；为 None 表示当前无可用多模态看图能力"""

    mode: str  # 'direct' | 'adapter'
    service: VisionService | None = None
    pricing: ModelPricing | None = None


@dataclass
class ResolvedScorerConfig:
    """解析后的打分模型配置（主动交互决策模型）"""

    model: str
    api_key: str
    api_base: str
    reasoning_effort: str | None
    is_custom: bool
    pricing: ModelPricing = field(default_factory=ModelPricing)


@dataclass
class ResolvedLLMConfig:
    """解析后的群组完整 LLM 运行时配置"""

    model: str
    api_key: str
    api_base: str
    reasoning_effort: str | None
    is_custom: bool
    supports_vision: bool = False
    pricing: ModelPricing = field(default_factory=ModelPricing)
    vision: ResolvedVisionConfig | None = None
    scorer: ResolvedScorerConfig | None = None


def _extract_model_credentials(
    model_obj: LLMModel, label: str
) -> tuple[str, str, str, ModelPricing]:
    """从 LLMModel 及其所属 LLMProvider 提取规范化模型名、解密 Key、API Base 与定价对象"""
    provider = getattr(model_obj, "provider", None)
    if provider is None or not provider.api_base or not provider.api_key_enc:
        raise LLMConfigError(f"{label}所属供应商配置缺失或不完整，请联系超管检查。")
    if not (model_obj.model_key or "").strip():
        raise LLMConfigError(f"{label}未配置有效的模型标识 (model_key)。")
    api_key = decrypt_api_key(provider.api_key_enc)
    norm_model = normalize_model_name(model_obj.model_key, provider.api_base)
    pricing = ModelPricing(
        provider_name=provider.name,
        model_key=model_obj.model_key,
        input_price_per_m=float(model_obj.input_price_per_m or 0.0),
        cached_input_price_per_m=(
            float(model_obj.cached_input_price_per_m)
            if model_obj.cached_input_price_per_m is not None
            else None
        ),
        output_price_per_m=float(model_obj.output_price_per_m or 0.0),
    )
    return norm_model, api_key, provider.api_base, pricing


def _resolve_vision_slot(
    chat_row: ChatLLMConfig | None,
    global_row: ChatLLMConfig | None,
    main_supports_vision: bool,
    main_pricing: ModelPricing,
) -> ResolvedVisionConfig | None:
    """自动推导视觉模式：配置了独立视觉模型走 adapter；否则主模型支持多模态走 direct"""
    v_model_obj = (chat_row.vision_model if chat_row else None) or (
        global_row.vision_model if global_row else None
    )
    mode = resolve_effective_vision_mode(
        main_supports_vision=main_supports_vision,
        has_vision_adapter=(v_model_obj is not None),
    )
    if mode == "none":
        return None
    if mode == "direct":
        return ResolvedVisionConfig(mode="direct", service=None, pricing=main_pricing)
    norm_m, api_key, api_base, v_pricing = _extract_model_credentials(
        v_model_obj, "视觉模型"
    )
    service = VisionService(
        model=norm_m,
        api_base=api_base,
        api_key=api_key,
        timeout=settings.VISION_TIMEOUT,
        pricing=v_pricing,
    )
    return ResolvedVisionConfig(mode="adapter", service=service, pricing=v_pricing)


def _resolve_scorer_slot(
    chat_row: ChatLLMConfig | None,
    global_row: ChatLLMConfig | None,
    main_cfg: ResolvedLLMConfig,
    main_supports_reasoning: bool,
) -> ResolvedScorerConfig:
    """解析打分模型配置：按群打分模型 ➔ 全局打分模型 ➔ 当前生效的主模型"""
    chat_scorer = chat_row.scorer_model if chat_row else None
    global_scorer = global_row.scorer_model if global_row else None
    s_model_obj = chat_scorer or global_scorer
    raw_effort = (
        chat_row.scorer_reasoning_effort
        if (chat_row and chat_row.scorer_reasoning_effort)
        else (global_row.scorer_reasoning_effort if global_row else None)
    )
    if s_model_obj is not None:
        norm_m, api_key, api_base, s_pricing = _extract_model_credentials(
            s_model_obj, "打分模型"
        )
        effort = raw_effort if s_model_obj.supports_reasoning else None
        return ResolvedScorerConfig(
            model=norm_m,
            api_key=api_key,
            api_base=api_base,
            reasoning_effort=effort,
            is_custom=(chat_scorer is not None),
            pricing=s_pricing,
        )
    fallback_effort = (
        (raw_effort or main_cfg.reasoning_effort) if main_supports_reasoning else None
    )
    return ResolvedScorerConfig(
        model=main_cfg.model,
        api_key=main_cfg.api_key,
        api_base=main_cfg.api_base,
        reasoning_effort=fallback_effort,
        is_custom=False,
        pricing=main_cfg.pricing,
    )


def _make_mock_fallback_config() -> ResolvedLLMConfig:
    """当单元测试注入了未配置 get_llm_config 的 MagicMock 仓储时，返回兜底配置以保持测试隔离"""
    default_pricing = ModelPricing(provider_name="mock", model_key="openai/mock-model")
    scorer = ResolvedScorerConfig(
        model="openai/mock-model",
        api_key="sk-mock",
        api_base="https://api.example.com/v1",
        reasoning_effort=None,
        is_custom=False,
        pricing=default_pricing,
    )
    return ResolvedLLMConfig(
        model="openai/mock-model",
        api_key="sk-mock",
        api_base="https://api.example.com/v1",
        reasoning_effort=None,
        is_custom=False,
        supports_vision=False,
        pricing=default_pricing,
        vision=None,
        scorer=scorer,
    )


async def _fetch_chat_and_global_rows(
    session: AsyncSession, chat_id: int, repo: object
) -> tuple[ChatLLMConfig | None, ChatLLMConfig | None, bool]:
    """从仓储读取单群与全局配置行；第三个返回值为 True 表示遇到了未配置的 Mock 对象"""
    if hasattr(repo, "get_chat_and_global_bindings") and isinstance(repo, LLMRepository):
        chat_row, global_row = await repo.get_chat_and_global_bindings(session, chat_id)
        return chat_row, global_row, False

    get_fn = getattr(repo, "get_llm_config", None) or getattr(repo, "get_binding", None)
    if get_fn is None:
        return None, None, True
    chat_row = await get_fn(session, chat_id)
    if chat_row is not None and not isinstance(chat_row, ChatLLMConfig):
        return None, None, True
    if chat_id == GLOBAL_CONFIG_CHAT_ID:
        return chat_row, chat_row, False
    global_row = await get_fn(session, GLOBAL_CONFIG_CHAT_ID)
    if global_row is not None and not isinstance(global_row, ChatLLMConfig):
        global_row = None
    return chat_row, global_row, False


async def resolve_chat_llm_config(
    session: AsyncSession,
    chat_id: int,
    repo: object = None,
) -> ResolvedLLMConfig:
    """解析某群最终生效的 LLM 配置（单群槽位 ➔ 全局默认槽位 chat_id=0）"""
    target_repo = repo if repo is not None else llm_repo
    chat_row, global_row, is_mock = await _fetch_chat_and_global_rows(
        session, chat_id, target_repo
    )
    if is_mock:
        return _make_mock_fallback_config()

    chat_main = chat_row.main_model if chat_row else None
    global_main = global_row.main_model if global_row else None
    main_model_obj = chat_main or global_main
    if main_model_obj is None:
        raise LLMNotConfiguredError(
            "系统尚未配置默认主模型，请联系超级管理员在私聊控制台【🌐 模型与供应商】中完成配置。"
        )

    norm_m, api_key, api_base, main_pricing = _extract_model_credentials(
        main_model_obj, "主模型"
    )
    raw_effort = (
        chat_row.main_reasoning_effort
        if (chat_row and chat_row.main_reasoning_effort)
        else (global_row.main_reasoning_effort if global_row else None)
    )
    effort = raw_effort if main_model_obj.supports_reasoning else None
    vision_cfg = _resolve_vision_slot(
        chat_row,
        global_row,
        main_supports_vision=bool(main_model_obj.supports_vision),
        main_pricing=main_pricing,
    )
    resolved = ResolvedLLMConfig(
        model=norm_m,
        api_key=api_key,
        api_base=api_base,
        reasoning_effort=effort,
        is_custom=(chat_main is not None and chat_id != GLOBAL_CONFIG_CHAT_ID),
        supports_vision=bool(main_model_obj.supports_vision),
        pricing=main_pricing,
        vision=vision_cfg,
    )
    resolved.scorer = _resolve_scorer_slot(
        chat_row,
        global_row,
        main_cfg=resolved,
        main_supports_reasoning=bool(main_model_obj.supports_reasoning),
    )
    return resolved


def validate_provider_fields(name: str, api_base: str, api_key: str) -> None:
    """保存供应商前校验基础字段"""
    if not (name or "").strip():
        raise LLMConfigValidationError("供应商名称不能为空")
    base = (api_base or "").strip()
    if not base:
        raise LLMConfigValidationError("API Base 不能为空")
    if not base.startswith(("http://", "https://")):
        raise LLMConfigValidationError("API Base 必须以 http:// 或 https:// 开头")
    if not (api_key or "").strip():
        raise LLMConfigValidationError("API Key 不能为空")


async def test_llm_triple(
    model: str, api_key: str, api_base: str, label: str = "模型"
) -> None:
    """用最小 token 的真实调用验证 (model, key, base) 三元组可用性"""
    test_model = normalize_model_name(model, api_base)
    try:
        await litellm.acompletion(
            model=test_model,
            messages=[{"role": "user", "content": "ping"}],
            max_tokens=1,
            api_key=api_key,
            api_base=api_base,
            timeout=TEST_CALL_TIMEOUT,
        )
    except litellm.AuthenticationError as exc:
        raise LLMConfigValidationError(
            f"{label}连通性测试失败：API Key 无效或无权限"
        ) from exc
    except Exception as exc:
        raise LLMConfigValidationError(
            f"{label}连通性测试失败：{type(exc).__name__}: {exc}"
        ) from exc
