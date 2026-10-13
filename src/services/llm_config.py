"""按群独立 LLM 配置：加密存取、解析、保存时校验。

决策口径（2026-10-10 Mike 拍板）：
1B. 整套必填：主配置 model / api_key / api_base 三件套必须齐全；
    视觉为可选子集：一旦填写 vision_model / vision_api_key 任一则 model/key/base 三件套必填；
    vision_mode 可独立设置（无需三件套）：direct = 强制主模型直接收图（须确认主模型支持多模态），
    adapter 无独立视觉模型时不生效，vision_mode 留空 = 视觉全部继承全局。
2B. 群 key 失效时直接报错，不回退全局 key。
3. 视觉纳入按群可配。
4. 打分模型（proactive scorer）按群可配：scorer_model 为空 = 继承
    全局 PROACTIVE_LLM_* → 本群主配置；一旦填写则 model/key/base 三件套必填。
"""

import logging
from dataclasses import dataclass

import litellm
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import settings
from src.db.models import ChatLLMConfig
from src.db.repositories.chat import ChatRepository
from src.services.vision import VisionService, resolve_effective_vision_mode

logger = logging.getLogger("memoflow.llm_config")

REASONING_EFFORT_CHOICES = ("low", "medium", "high")
VISION_MODE_CHOICES = ("auto", "direct", "adapter")
TEST_CALL_TIMEOUT = 15.0


class LLMConfigError(Exception):
    """按群 LLM 配置解析失败（损坏/解密失败），调用方应直接报错不回退全局"""


class LLMConfigValidationError(Exception):
    """保存时字段校验或连通性测试失败，提示超管修正后重试"""


def _get_fernet() -> Fernet:
    key = (settings.LLM_CONFIG_ENCRYPTION_KEY or "").strip()
    if not key:
        raise LLMConfigValidationError(
            "未配置 LLM_CONFIG_ENCRYPTION_KEY，无法保存按群 API Key。"
            "请在 .env 中设置（生成：python -c \"from cryptography.fernet import "
            "Fernet; print(Fernet.generate_key().decode())\"）"
        )
    try:
        return Fernet(key.encode())
    except Exception as exc:
        raise LLMConfigValidationError(f"LLM_CONFIG_ENCRYPTION_KEY 非法：{exc}")


def check_encryption_key() -> str | None:
    """启动时检查按群 Key 加密密钥；返回问题描述，无问题返回 None"""
    try:
        _get_fernet()
        return None
    except LLMConfigValidationError as exc:
        return str(exc)


def encrypt_api_key(plain: str) -> str:
    return _get_fernet().encrypt(plain.encode()).decode()


def decrypt_api_key(enc: str) -> str:
    try:
        fernet = _get_fernet()
    except LLMConfigValidationError as exc:
        # 加密密钥缺失/非法：调用方只捕获 LLMConfigError，统一包装
        raise LLMConfigError(f"按群 API Key 无法解密：{exc}") from exc
    try:
        return fernet.decrypt(enc.encode()).decode()
    except InvalidToken as exc:
        raise LLMConfigError(
            "按群 API Key 解密失败（加密密钥可能已更换），请联系超管重新配置。"
        ) from exc


def mask_api_key(plain: str | None) -> str:
    if not plain:
        return "未设置"
    if len(plain) <= 8:
        return "****"
    return f"{plain[:3]}…{plain[-4:]}"


def normalize_model_name(model: str, api_base: str | None) -> str:
    """与 AgentService 一致的 LiteLLM Provider 前缀防呆"""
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
    """解析后的按群视觉配置；为 None 表示视觉全部继承全局"""

    mode: str  # 'direct' | 'adapter'（已解析的最终生效模式；'none' 时直接返回 None）
    service: VisionService | None  # 仅 adapter 需要独立视觉服务；direct 复用主模型时为 None


@dataclass
class ResolvedScorerConfig:
    """解析后的打分模型配置（主动交互决策轻量模型）"""

    model: str
    api_key: str
    api_base: str
    reasoning_effort: str | None
    is_custom: bool  # 是否走了按群打分配置


@dataclass
class ResolvedLLMConfig:
    model: str
    api_key: str
    api_base: str
    reasoning_effort: str | None
    is_custom: bool  # 是否走了按群配置（决定 key 失效时直接报错还是走原有逻辑）
    vision: ResolvedVisionConfig | None = None
    scorer: ResolvedScorerConfig | None = None


def _resolve_vision(row: ChatLLMConfig, main_model: str) -> ResolvedVisionConfig | None:
    vmode_raw = (row.vision_mode or "").strip().lower()
    if not row.vision_model and not vmode_raw:
        return None
    mode = resolve_effective_vision_mode(
        vision_mode=(row.vision_mode or "auto"),
        vision_model=row.vision_model,
        main_model=main_model,
    )
    if mode == "none":
        # 如 adapter 无独立视觉模型：视觉不生效，完全继承全局
        return None
    service: VisionService | None = None
    if row.vision_model:
        try:
            api_key = decrypt_api_key(row.vision_api_key_enc or "")
        except LLMConfigError:
            raise
        service = VisionService(
            model=row.vision_model,
            api_base=row.vision_api_base,
            api_key=api_key,
            timeout=row.vision_timeout or settings.VISION_TIMEOUT,
        )
    # vision_model 为空但 vision_mode=direct：强制主模型直接收图，不需要独立视觉服务
    return ResolvedVisionConfig(mode=mode, service=service)


async def resolve_chat_llm_config(
    session: AsyncSession,
    chat_id: int,
    repo: ChatRepository,
) -> ResolvedLLMConfig:
    """解析某群最终生效的 LLM 配置。无按群配置行 → 全部取全局 settings。

    DB 查询：1 次 chat_llm_configs 主键点查。
    解密失败抛 LLMConfigError（调用方直接报错，不回退全局）。
    """
    row = await repo.get_llm_config(session, chat_id)
    if row is not None and not isinstance(row, ChatLLMConfig):
        # 防御：DI 注入的 mock 仓储可能返回非实体对象，此时视为无配置
        logger.warning("按群 LLM 配置返回了非预期类型 %s，已忽略", type(row).__name__)
        row = None
    if row is None:
        main = ResolvedLLMConfig(
            model=settings.LLM_MODEL,
            api_key=settings.LLM_API_KEY,
            api_base=settings.LLM_API_BASE,
            reasoning_effort=settings.LLM_REASONING_EFFORT,
            is_custom=False,
            vision=None,
        )
    else:
        # 1B 整套必填的防御性校验：历史脏数据缺件时视为配置损坏
        if not row.model or not row.api_key_enc or not row.api_base:
            raise LLMConfigError("按群 LLM 配置不完整（缺 model/key/base），请联系超管重新配置。")
        model = normalize_model_name(row.model, row.api_base)
        main = ResolvedLLMConfig(
            model=model,
            api_key=decrypt_api_key(row.api_key_enc),
            api_base=row.api_base,
            reasoning_effort=row.reasoning_effort,
            is_custom=True,
            vision=_resolve_vision(row, main_model=model),
        )
    main.scorer = _resolve_scorer(row, main)
    return main


def _resolve_scorer(
    row: ChatLLMConfig | None, main: ResolvedLLMConfig
) -> ResolvedScorerConfig:
    """解析打分模型配置。回退链：按群打分配置 → 全局 PROACTIVE_LLM_* → 本群主配置。

    无按群行且全局 PROACTIVE_LLM_* 为空时，退化为今日行为（PROACTIVE_* 或 LLM_*）。
    """
    if row is not None and (row.scorer_model or "").strip():
        if not row.scorer_api_key_enc or not (row.scorer_api_base or "").strip():
            raise LLMConfigError(
                "按群打分模型配置不完整（缺 key/base），请联系超管重新配置。"
            )
        return ResolvedScorerConfig(
            model=normalize_model_name(row.scorer_model, row.scorer_api_base),
            api_key=decrypt_api_key(row.scorer_api_key_enc),
            api_base=row.scorer_api_base,
            reasoning_effort=row.scorer_reasoning_effort
            or settings.PROACTIVE_LLM_REASONING_EFFORT
            or main.reasoning_effort,
            is_custom=True,
        )
    return ResolvedScorerConfig(
        model=settings.PROACTIVE_LLM_MODEL or main.model,
        api_key=settings.PROACTIVE_LLM_API_KEY or main.api_key,
        api_base=settings.PROACTIVE_LLM_API_BASE or main.api_base,
        reasoning_effort=settings.PROACTIVE_LLM_REASONING_EFFORT
        or main.reasoning_effort,
        is_custom=False,
    )


def is_scorer_customized(cfg: dict) -> bool:
    """打分模型是否走了按群配置（scorer_model / scorer_api_key 任一填写即视为定制）"""
    return bool(
        (cfg.get("scorer_model") or "").strip()
        or (cfg.get("scorer_api_key") or "").strip()
    )


def validate_llm_config_fields(cfg: dict) -> None:
    """保存前校验合并后的字段完整性（1B 整套必填）。cfg 为合并已保存行+草稿的 dict。"""
    if not (cfg.get("model") or "").strip():
        raise LLMConfigValidationError("主模型未填写")
    if not (cfg.get("api_key") or "").strip():
        raise LLMConfigValidationError("API Key 未填写")
    base = (cfg.get("api_base") or "").strip()
    if not base:
        raise LLMConfigValidationError("API Base 未填写")
    if not base.startswith(("http://", "https://")):
        raise LLMConfigValidationError("API Base 必须以 http:// 或 https:// 开头")
    effort = (cfg.get("reasoning_effort") or "").strip().lower()
    if effort and effort not in REASONING_EFFORT_CHOICES:
        raise LLMConfigValidationError("思考等级只能是 low / medium / high 或留空")

    vision_customized = bool((cfg.get("vision_model") or "").strip() or (cfg.get("vision_api_key") or "").strip())
    if vision_customized:
        if not (cfg.get("vision_model") or "").strip():
            raise LLMConfigValidationError("填写了视觉 Key 则视觉模型必填")
        if not (cfg.get("vision_api_key") or "").strip():
            raise LLMConfigValidationError("填写了视觉模型则视觉 Key 必填")
        vbase_req = (cfg.get("vision_api_base") or "").strip()
        if not vbase_req:
            raise LLMConfigValidationError("填写了视觉模型则视觉 Base 必填")
    vmode = (cfg.get("vision_mode") or "").strip().lower()
    if vmode and vmode not in VISION_MODE_CHOICES:
        raise LLMConfigValidationError("视觉模式只能是 auto / direct / adapter 或留空")
    vbase = (cfg.get("vision_api_base") or "").strip()
    if vbase and not vbase.startswith(("http://", "https://")):
        raise LLMConfigValidationError("视觉 Base 必须以 http:// 或 https:// 开头")
    vtimeout = cfg.get("vision_timeout")
    if vtimeout is not None:
        try:
            if float(vtimeout) <= 0:
                raise LLMConfigValidationError("视觉超时必须是正数")
        except (TypeError, ValueError):
            raise LLMConfigValidationError("视觉超时必须是数字")

    # 打分模型：可选子集，scorer_model 为空 = 继承全局 PROACTIVE_LLM_* → 本群主配置
    if is_scorer_customized(cfg):
        if not (cfg.get("scorer_model") or "").strip():
            raise LLMConfigValidationError("填写了打分 Key 则打分模型必填")
        if not (cfg.get("scorer_api_key") or "").strip():
            raise LLMConfigValidationError("填写了打分模型则打分 Key 必填")
        sbase = (cfg.get("scorer_api_base") or "").strip()
        if not sbase:
            raise LLMConfigValidationError("打分 Base 未填写")
        if not sbase.startswith(("http://", "https://")):
            raise LLMConfigValidationError("打分 Base 必须以 http:// 或 https:// 开头")
    seffort = (cfg.get("scorer_reasoning_effort") or "").strip().lower()
    if seffort and seffort not in REASONING_EFFORT_CHOICES:
        raise LLMConfigValidationError("打分思考等级只能是 low / medium / high 或留空")


async def test_llm_triple(model: str, api_key: str, api_base: str, label: str = "主模型") -> None:
    """用最小 token 的真实调用验证 (model, key, base) 三元组可用性。"""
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
        raise LLMConfigValidationError(f"{label}连通性测试失败：API Key 无效或无权限") from exc
    except Exception as exc:
        raise LLMConfigValidationError(
            f"{label}连通性测试失败：{type(exc).__name__}: {exc}"
        ) from exc
