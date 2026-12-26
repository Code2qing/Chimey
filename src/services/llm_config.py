"""动态 LLM 供应商与角色槽位配置：加密存取、三级回退解析、模型列表拉取与连通性测试。"""

import logging

from sqlalchemy.ext.asyncio import AsyncSession

from src.db.models import ChatLLMConfig, LLMModel
from src.db.repositories.llm import LLMRepository, llm_repo
from src.i18n import t
from src.services.billing import GLOBAL_CONFIG_CHAT_ID, ModelPricing
from src.services.global_config import get_global_config
from src.services.llm import (
    DEFAULT_LLM_PROTOCOL,
    LLMAuthError,
    LLMError,
    RemoteModelInfo,
    llm_list_models,
    llm_test_connection,
    normalize_llm_protocol,
)
from src.services.llm_types import (
    ResolvedLLMConfig,
    ResolvedMemoryModelConfig,
    ResolvedScorerConfig,
    ResolvedVisionConfig,
    normalize_model_name,
)
from src.services.vision import resolve_effective_vision_mode
from src.utils.crypto import (
    SecretDecryptError,
    SecretKeyConfigError,
    decrypt_secret,
    encrypt_secret,
    mask_secret,
)

logger = logging.getLogger("chimey.llm_config")

REASONING_EFFORT_CHOICES = ("low", "medium", "high")
TEST_CALL_TIMEOUT = 15.0


class LLMConfigError(Exception):
    """LLM 配置解析失败（未配置全局模型 / 密钥损坏 / 解密失败）"""


class LLMNotConfiguredError(LLMConfigError):
    """系统尚未配置全局或本群主模型"""


class LLMConfigValidationError(Exception):
    """保存供应商/模型时字段校验或连通性测试失败"""


def check_encryption_key() -> str | None:
    """启动时检查 API Key 加密密钥；返回问题描述，无问题返回 None"""
    try:
        encrypt_secret("ping")
        return None
    except SecretKeyConfigError as exc:
        return str(exc)


def encrypt_api_key(plain: str) -> str:
    try:
        return encrypt_secret(plain)
    except SecretKeyConfigError as exc:
        raise LLMConfigValidationError(str(exc)) from exc


def decrypt_api_key(enc: str, *, locale: str | None = None) -> str:
    try:
        return decrypt_secret(enc)
    except SecretKeyConfigError as exc:
        raise LLMConfigError(t("adm.llm.err.decrypt_key_cfg", locale, error=exc)) from exc
    except SecretDecryptError as exc:
        raise LLMConfigError(t("adm.llm.err.decrypt_failed", locale)) from exc


def mask_api_key(plain: str | None, *, locale: str | None = None) -> str:
    return mask_secret(plain, locale=locale)


def _extract_model_credentials(
    model_obj: LLMModel,
    label: str,
    *,
    locale: str | None = None,
) -> tuple[str, str, str, str, ModelPricing]:
    """从 LLMModel 及其所属 LLMProvider 提取 (model_key, api_key, api_base, protocol, pricing)。"""
    provider = getattr(model_obj, "provider", None)
    if provider is None or not provider.api_base or not provider.api_key_enc:
        raise LLMConfigError(t("adm.llm.err.provider_incomplete", locale, label=label))
    clean_model = normalize_model_name(model_obj.model_key)
    if not clean_model:
        raise LLMConfigError(t("adm.llm.err.model_key_empty", locale, label=label))
    api_key = decrypt_api_key(provider.api_key_enc, locale=locale)
    protocol = normalize_llm_protocol(getattr(provider, "protocol", DEFAULT_LLM_PROTOCOL))
    pricing = ModelPricing(
        provider_name=provider.name,
        model_key=clean_model,
        input_price_per_m=float(model_obj.input_price_per_m or 0.0),
        cached_input_price_per_m=(
            float(model_obj.cached_input_price_per_m)
            if model_obj.cached_input_price_per_m is not None
            else None
        ),
        output_price_per_m=float(model_obj.output_price_per_m or 0.0),
    )
    return clean_model, api_key, provider.api_base, protocol, pricing


def _is_same_model(a: LLMModel | None, b: LLMModel | None) -> bool:
    if a is None or b is None:
        return False
    if a.id is not None and b.id is not None and a.id == b.id:
        return True
    return a.provider_id == b.provider_id and a.model_key == b.model_key


def _resolve_vision_slot(
    chat_row: ChatLLMConfig | None,
    global_row: ChatLLMConfig | None,
    main_model_obj: LLMModel,
    main_pricing: ModelPricing,
    *,
    locale: str | None = None,
) -> ResolvedVisionConfig | None:
    """自动推导视觉模式：配置了不同于主模型的独立视觉模型（或主模型不支持多模态）走 adapter；否则主模型支持多模态走 direct"""
    v_model_obj = (chat_row.vision_model if chat_row else None) or (
        global_row.vision_model if global_row else None
    )
    main_supports_vision = bool(main_model_obj.supports_vision)
    same_as_main = _is_same_model(v_model_obj, main_model_obj)
    mode = resolve_effective_vision_mode(
        main_supports_vision=main_supports_vision,
        has_vision_adapter=(v_model_obj is not None),
        vision_is_same_as_main=same_as_main,
    )
    if mode == "none":
        return None
    if mode == "direct":
        return ResolvedVisionConfig(mode="direct", pricing=main_pricing)
    clean_m, api_key, api_base, protocol, v_pricing = _extract_model_credentials(
        v_model_obj, t("adm.llm.slot_label.vision", locale), locale=locale
    )
    return ResolvedVisionConfig(
        mode="adapter",
        model=clean_m,
        api_key=api_key,
        api_base=api_base,
        protocol=protocol,
        timeout=get_global_config().vision_timeout,
        pricing=v_pricing,
    )


def _resolve_scorer_slot(
    chat_row: ChatLLMConfig | None,
    global_row: ChatLLMConfig | None,
    main_cfg: ResolvedLLMConfig,
    *,
    locale: str | None = None,
) -> ResolvedScorerConfig:
    """解析打分模型配置：按群打分模型 ➔ 全局打分模型 ➔ 当前生效的主模型"""
    chat_scorer = chat_row.scorer_model if chat_row else None
    global_scorer = global_row.scorer_model if global_row else None
    if chat_scorer is not None:
        s_model_obj = chat_scorer
        raw_effort = chat_row.scorer_reasoning_effort if chat_row else None
        is_custom = True
    elif global_scorer is not None:
        s_model_obj = global_scorer
        raw_effort = global_row.scorer_reasoning_effort if global_row else None
        is_custom = False
    else:
        return ResolvedScorerConfig(
            model=main_cfg.model,
            api_key=main_cfg.api_key,
            api_base=main_cfg.api_base,
            protocol=main_cfg.protocol,
            reasoning_effort=main_cfg.reasoning_effort,
            is_custom=False,
            pricing=main_cfg.pricing,
        )

    clean_m, api_key, api_base, protocol, s_pricing = _extract_model_credentials(
        s_model_obj, t("adm.llm.slot_label.scorer", locale), locale=locale
    )
    effort = raw_effort if s_model_obj.supports_reasoning else None
    return ResolvedScorerConfig(
        model=clean_m,
        api_key=api_key,
        api_base=api_base,
        protocol=protocol,
        reasoning_effort=effort,
        is_custom=is_custom,
        pricing=s_pricing,
    )


def _resolve_memory_slot(
    chat_row: ChatLLMConfig | None,
    global_row: ChatLLMConfig | None,
    *,
    locale: str | None = None,
) -> ResolvedMemoryModelConfig | None:
    """解析后台记忆提炼模型配置：按群记忆模型 ➔ 全局记忆模型 ➔ None（交由 effective_memory 回退）。"""
    chat_mem = getattr(chat_row, "memory_model", None) if chat_row else None
    global_mem = getattr(global_row, "memory_model", None) if global_row else None
    if chat_mem is not None:
        m_obj = chat_mem
        is_custom = True
    elif global_mem is not None:
        m_obj = global_mem
        is_custom = False
    else:
        return None
    clean_m, api_key, api_base, protocol, m_pricing = _extract_model_credentials(
        m_obj, t("adm.llm.slot_label.memory", locale), locale=locale
    )
    return ResolvedMemoryModelConfig(
        model=clean_m,
        api_key=api_key,
        api_base=api_base,
        protocol=protocol,
        is_custom=is_custom,
        pricing=m_pricing,
    )


async def _fetch_chat_and_global_rows(
    session: AsyncSession, chat_id: int, repo: object
) -> tuple[ChatLLMConfig | None, ChatLLMConfig | None]:
    """从仓储读取单群与全局配置行；仓储不满足契约或返回非法类型时抛 LLMConfigError"""
    if hasattr(repo, "get_chat_and_global_bindings") and isinstance(repo, LLMRepository):
        return await repo.get_chat_and_global_bindings(session, chat_id)

    get_fn = getattr(repo, "get_llm_config", None) or getattr(repo, "get_binding", None)
    if get_fn is None:
        raise LLMConfigError("LLM 配置仓储缺少查询接口 (get_llm_config / get_binding)。")
    chat_row = await get_fn(session, chat_id)
    if chat_row is not None and not isinstance(chat_row, ChatLLMConfig):
        raise LLMConfigError(
            f"按群 LLM 配置返回了非法类型 {type(chat_row).__name__}。"
        )
    if chat_id == GLOBAL_CONFIG_CHAT_ID:
        return chat_row, chat_row
    global_row = await get_fn(session, GLOBAL_CONFIG_CHAT_ID)
    if global_row is not None and not isinstance(global_row, ChatLLMConfig):
        global_row = None
    return chat_row, global_row


async def resolve_chat_llm_config(
    session: AsyncSession,
    chat_id: int,
    repo: object = None,
    *,
    locale: str | None = None,
) -> ResolvedLLMConfig:
    """解析某群最终生效的 LLM 配置（单群槽位 ➔ 全局默认槽位 chat_id=0）"""
    target_repo = repo if repo is not None else llm_repo
    chat_row, global_row = await _fetch_chat_and_global_rows(
        session, chat_id, target_repo
    )

    chat_main = chat_row.main_model if chat_row else None
    global_main = global_row.main_model if global_row else None
    if chat_main is not None:
        main_model_obj = chat_main
        raw_effort = chat_row.main_reasoning_effort if chat_row else None
        is_custom = chat_id != GLOBAL_CONFIG_CHAT_ID
    elif global_main is not None:
        main_model_obj = global_main
        raw_effort = global_row.main_reasoning_effort if global_row else None
        is_custom = False
    else:
        raise LLMNotConfiguredError(t("adm.llm.err.not_configured", locale))

    clean_m, api_key, api_base, protocol, main_pricing = _extract_model_credentials(
        main_model_obj, t("adm.llm.slot_label.main", locale), locale=locale
    )
    effort = raw_effort if main_model_obj.supports_reasoning else None
    vision_cfg = _resolve_vision_slot(
        chat_row,
        global_row,
        main_model_obj=main_model_obj,
        main_pricing=main_pricing,
        locale=locale,
    )
    resolved = ResolvedLLMConfig(
        model=clean_m,
        api_key=api_key,
        api_base=api_base,
        protocol=protocol,
        reasoning_effort=effort,
        is_custom=is_custom,
        supports_vision=bool(main_model_obj.supports_vision),
        pricing=main_pricing,
        vision=vision_cfg,
    )
    resolved.scorer = _resolve_scorer_slot(
        chat_row,
        global_row,
        main_cfg=resolved,
        locale=locale,
    )
    resolved.memory = _resolve_memory_slot(
        chat_row,
        global_row,
        locale=locale,
    )
    return resolved


def validate_provider_fields(
    name: str,
    api_base: str,
    api_key: str,
    protocol: str = DEFAULT_LLM_PROTOCOL,
    *,
    locale: str | None = None,
) -> None:
    """保存供应商前校验基础字段"""
    if not (name or "").strip():
        raise LLMConfigValidationError(t("adm.llm.err.val_name_empty", locale))
    base = (api_base or "").strip()
    if not base:
        raise LLMConfigValidationError(t("adm.llm.err.val_base_empty", locale))
    if not base.startswith(("http://", "https://")):
        raise LLMConfigValidationError(t("adm.llm.err.val_base_scheme", locale))
    if not (api_key or "").strip():
        raise LLMConfigValidationError(t("adm.llm.err.val_key_empty", locale))
    normalize_llm_protocol(protocol)


async def test_llm_triple(
    model: str,
    api_key: str,
    api_base: str,
    label: str = "模型",
    protocol: str = DEFAULT_LLM_PROTOCOL,
    *,
    locale: str | None = None,
) -> None:
    """用最小 token 的真实调用验证 (protocol, model, key, base) 可用性"""
    clean_model = normalize_model_name(model)
    try:
        await llm_test_connection(
            protocol=protocol,
            model=clean_model,
            api_base=api_base,
            api_key=api_key,
            timeout=TEST_CALL_TIMEOUT,
        )
    except LLMAuthError as exc:
        raise LLMConfigValidationError(
            t("adm.llm.err.test_auth", locale, label=label)
        ) from exc
    except Exception as exc:
        raise LLMConfigValidationError(
            t("adm.llm.err.test_failed", locale, label=label, error=f"{type(exc).__name__}: {exc}")
        ) from exc


async def fetch_provider_models(
    api_base: str,
    api_key: str,
    protocol: str = DEFAULT_LLM_PROTOCOL,
    timeout: float = TEST_CALL_TIMEOUT,
    *,
    locale: str | None = None,
) -> list[RemoteModelInfo]:
    """拉取上游供应商的可用模型列表（用于管理面板一键导入与供应商连通校验）。"""
    try:
        return await llm_list_models(
            protocol=protocol, api_base=api_base, api_key=api_key, timeout=timeout
        )
    except LLMAuthError as exc:
        raise LLMConfigValidationError(t("adm.llm.err.fetch_auth", locale)) from exc
    except LLMError as exc:
        raise LLMConfigValidationError(
            t("adm.llm.err.fetch_failed", locale, error=exc)
        ) from exc
    except Exception as exc:
        raise LLMConfigValidationError(
            t("adm.llm.err.fetch_failed", locale, error=f"{type(exc).__name__}: {exc}")
        ) from exc
