"""标准 OpenAI 兼容协议的纯 httpx 向量嵌入服务（支持总开关、维度一致性校验与连通性测试）。"""

import asyncio
import re
import time

import httpx

from src.db.session import get_db_embedding_dimensions
from src.i18n import t
from src.services.global_config import get_global_config
from src.services.llm.base import build_http_timeout
from src.services.llm.errors import (
    LLMAuthError,
    LLMRateLimitError,
    LLMRequestError,
    raise_for_llm_status,
)
from src.services.llm.factory import get_shared_http_client


def clean_embedding_text(text: str) -> str:
    """清理多余空白与冗余换行符，避免无效 Token 浪费，同时保留必要的行结构"""
    if not text:
        return " "
    lines = [re.sub(r"[^\S\r\n]+", " ", line).strip() for line in text.splitlines()]
    cleaned = "\n".join(line for line in lines if line)
    return cleaned if cleaned else " "


def build_embedding_endpoint(api_base: str) -> str:
    """规范化 OpenAI 兼容 /embeddings 端点路径（避免重复拼接 /embeddings）。"""
    base = (api_base or "").strip().rstrip("/")
    if base.endswith("/embeddings"):
        return base
    return f"{base}/embeddings"


class EmbeddingNotConfiguredError(RuntimeError):
    """Embedding 模型或 API Base 尚未配置时抛出的快速失败异常。"""


class EmbeddingDisabledError(RuntimeError):
    """Embedding 总开关关闭时抛出的快速失败异常。"""


class EmbeddingDimensionMismatchError(RuntimeError):
    """上游返回的向量维度与当前数据库列维度不一致时抛出的异常。"""

    def __init__(self, expected: int, actual: int, *, locale: str | None = None) -> None:
        super().__init__(
            t("ret.err.embed_dim_mismatch", locale, expected=expected, actual=actual)
        )
        self.expected = expected
        self.actual = actual


class EmbeddingService:
    """标准 OpenAI 兼容协议的向量嵌入服务（纯 httpx 直连，不再依赖 LiteLLM）。"""

    def __init__(
        self,
        model: str | None = None,
        api_base: str | None = None,
        api_key: str | None = None,
        dimensions: int | None = None,
        query_instruction: str | None = None,
        enabled: bool | None = None,
        batch_size: int = 32,
        max_retries: int = 3,
        timeout: float = 30.0,
    ):
        self._model_override = model
        self._api_base_override = api_base
        self._api_key_override = api_key
        self._dimensions_override = dimensions
        self._query_instruction_override = query_instruction
        self._enabled_override = enabled
        self.batch_size = batch_size
        self.max_retries = max_retries
        self.timeout = timeout

    @property
    def dimensions(self) -> int:
        if self._dimensions_override is not None:
            return self._dimensions_override
        return get_db_embedding_dimensions()

    @property
    def is_enabled(self) -> bool:
        if self._enabled_override is not None:
            return self._enabled_override
        return bool(get_global_config().embedding_enabled)

    @property
    def api_base(self) -> str:
        raw = (
            self._api_base_override
            if self._api_base_override is not None
            else get_global_config().embedding_api_base
        )
        return (raw or "").strip()

    @property
    def model(self) -> str:
        raw_model = (
            self._model_override
            if self._model_override is not None
            else get_global_config().embedding_model
        )
        return (raw_model or "").strip()

    @property
    def is_configured(self) -> bool:
        """严格要求 Embedding 模型与 API Base 均非空才视为已配置。"""
        return bool(self.model and self.api_base)

    @property
    def is_active(self) -> bool:
        """开关开启且模型与接口地址均已配置时视为处于激活状态。"""
        return self.is_enabled and self.is_configured

    @property
    def api_key(self) -> str:
        raw = (
            self._api_key_override
            if self._api_key_override is not None
            else get_global_config().embedding_api_key
        )
        return (raw or "").strip()

    @property
    def query_instruction(self) -> str:
        return (
            self._query_instruction_override
            if self._query_instruction_override is not None
            else get_global_config().embedding_query_instruction
        )

    def format_query_text(self, query: str, instruction: str | None = None) -> str:
        """针对非对称检索模型（如 Qwen3-Embedding、BGE）在 Query 端添加前缀指令。"""
        inst = self.query_instruction if instruction is None else instruction
        cleaned_query = query.strip()
        if inst:
            return f"{inst}{cleaned_query}"
        return cleaned_query

    async def get_query_embedding(self, query: str, instruction: str | None = None) -> list[float]:
        """专门用于检索侧 Query 的向量化，根据配置自动补充任务 Instruct 前缀。"""
        formatted = self.format_query_text(query, instruction=instruction)
        return await self.get_embedding(formatted)

    async def get_embedding(self, text: str) -> list[float]:
        """单条文本向量化。"""
        res = await self.get_embeddings([text])
        return res[0]

    async def get_embeddings(
        self, texts: list[str], *, check_dimension: bool = True
    ) -> list[list[float]]:
        """批量文本向量化（支持自动分批、指数退避重试与维度一致性校验）。"""
        if not texts:
            return []
        if not self.is_configured:
            raise EmbeddingNotConfiguredError(
                "Embedding 未配置（需在全局配置【🧠 向量与检索】中填写 Embedding 模型与 API Base）"
            )

        cleaned_texts = [clean_embedding_text(t) for t in texts]
        all_embeddings: list[list[float]] = []

        for i in range(0, len(cleaned_texts), self.batch_size):
            batch = cleaned_texts[i : i + self.batch_size]
            batch_embeddings = await self._embed_batch_with_retry(
                batch, check_dimension=check_dimension
            )
            all_embeddings.extend(batch_embeddings)

        return all_embeddings

    def _validate_vectors(
        self,
        vectors: list[list[float]],
        check_dimension: bool,
        *,
        locale: str | None = None,
    ) -> None:
        if not check_dimension or not vectors:
            return
        expected = self.dimensions
        for vec in vectors:
            if len(vec) != expected:
                raise EmbeddingDimensionMismatchError(
                    expected=expected, actual=len(vec), locale=locale
                )

    async def _post_embeddings(
        self,
        model: str,
        api_base: str,
        api_key: str,
        batch: list[str],
        *,
        locale: str | None = None,
    ) -> list[list[float]]:
        endpoint = build_embedding_endpoint(api_base)
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        payload = {"model": model, "input": batch}
        client = get_shared_http_client()
        try:
            resp = await client.post(
                endpoint, json=payload, headers=headers, timeout=build_http_timeout(self.timeout)
            )
        except httpx.HTTPError as exc:
            raise LLMRequestError(t("ret.err.embed_network", locale, error=exc)) from exc
        raise_for_llm_status(resp, t("ret.err.embed_label", locale), locale=locale)
        try:
            body = resp.json()
        except Exception as exc:
            raise LLMRequestError(t("ret.err.embed_non_json", locale, error=exc)) from exc
        raw_data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(raw_data, list) or len(raw_data) != len(batch):
            raise LLMRequestError(t("ret.err.embed_data_mismatch", locale))
        ordered = sorted(raw_data, key=lambda x: x.get("index", 0) if isinstance(x, dict) else 0)
        vectors: list[list[float]] = []
        for item in ordered:
            vec = item.get("embedding") if isinstance(item, dict) else None
            if not isinstance(vec, list) or not vec:
                raise LLMRequestError(t("ret.err.embed_vec_missing", locale))
            vectors.append([float(v) for v in vec])
        return vectors

    async def _embed_batch_with_retry(
        self, batch: list[str], *, check_dimension: bool = True
    ) -> list[list[float]]:
        """带指数退避的单批次嵌入调用（鉴权与维度错误快速失败，不无谓重试）。"""
        last_exception: Exception | None = None
        for attempt in range(self.max_retries):
            try:
                api_base = self.api_base
                model = self.model
                if not model or not api_base:
                    raise EmbeddingNotConfiguredError(
                        "Embedding 未配置（需在全局配置【🧠 向量与检索】中填写 Embedding 模型与 API Base）"
                    )
                vectors = await self._post_embeddings(model, api_base, self.api_key, batch)
                self._validate_vectors(vectors, check_dimension=check_dimension)
                return vectors
            except (
                LLMAuthError,
                EmbeddingNotConfiguredError,
                EmbeddingDimensionMismatchError,
            ):
                raise
            except (LLMRateLimitError, Exception) as exc:
                last_exception = exc
                if attempt == self.max_retries - 1:
                    raise
                await asyncio.sleep(2**attempt)

        raise last_exception or RuntimeError("Embedding failed after retries")

    async def test_connection(self, *, locale: str | None = None) -> tuple[int, float]:
        """执行单条 Embedding 连通性与维度实测，返回 (向量维度, 耗时秒数)。"""
        if not self.is_configured:
            raise EmbeddingNotConfiguredError(t("ret.err.embed_not_configured", locale))
        t_start = time.perf_counter()
        vectors = await self._post_embeddings(
            self.model,
            self.api_base,
            self.api_key,
            ["Chimey embedding connectivity test"],
            locale=locale,
        )
        elapsed = time.perf_counter() - t_start
        self._validate_vectors(vectors, check_dimension=True, locale=locale)
        return len(vectors[0]), elapsed


embedding_service = EmbeddingService()

__all__ = [
    "EmbeddingDimensionMismatchError",
    "EmbeddingDisabledError",
    "EmbeddingNotConfiguredError",
    "EmbeddingService",
    "build_embedding_endpoint",
    "clean_embedding_text",
    "embedding_service",
]
