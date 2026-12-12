import asyncio
import re

import litellm

from src.services.global_config import get_global_config
from src.services.llm_types import normalize_model_name


def clean_embedding_text(text: str) -> str:
    """清理多余空白与冗余换行符，避免无效 Token 浪费，同时保留必要的行结构"""
    if not text:
        return " "
    # 去除每行首尾空白并将行内多个连续空白压缩为单空格
    lines = [re.sub(r"[^\S\r\n]+", " ", line).strip() for line in text.splitlines()]
    # 保留非空行，以单个换行符拼接
    cleaned = "\n".join(line for line in lines if line)
    return cleaned if cleaned else " "


class EmbeddingNotConfiguredError(RuntimeError):
    """Embedding 模型或 API Base 尚未配置时抛出的快速失败异常。"""


class EmbeddingService:
    """标准 OpenAI 兼容协议的向量嵌入服务"""

    def __init__(
        self,
        model: str | None = None,
        api_base: str | None = None,
        api_key: str | None = None,
        dimensions: int = 1024,
        query_instruction: str | None = None,
        batch_size: int = 32,
        max_retries: int = 3,
    ):
        self._model_override = model
        self._api_base_override = api_base
        self._api_key_override = api_key
        self.dimensions = dimensions
        self._query_instruction_override = query_instruction
        self.batch_size = batch_size
        self.max_retries = max_retries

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
        cleaned = (raw_model or "").strip()
        if not cleaned:
            return ""
        return normalize_model_name(cleaned, self.api_base or None)

    @property
    def is_configured(self) -> bool:
        """严格要求 Embedding 模型与 API Base 均非空才视为已配置。"""
        return bool(self.model and self.api_base)

    @property
    def api_key(self) -> str:
        return (
            self._api_key_override
            if self._api_key_override is not None
            else get_global_config().embedding_api_key
        )

    @property
    def query_instruction(self) -> str:
        return (
            self._query_instruction_override
            if self._query_instruction_override is not None
            else get_global_config().embedding_query_instruction
        )

    def format_query_text(self, query: str, instruction: str | None = None) -> str:
        """针对非对称检索模型（如 Qwen3-Embedding、BGE）在 Query 端添加前缀指令。

        官方提示：在大部分检索场景下，Query 端缺少 Instruct 会导致 1%~5% 的召回精度下降。
        文档侧（Chunk 分块入库）保持原文直接 Embedding，仅在检索端对 Query 添加任务 Instruct。
        """
        inst = self.query_instruction if instruction is None else instruction
        cleaned_query = query.strip()
        if inst:
            return f"{inst}{cleaned_query}"
        return cleaned_query

    async def get_query_embedding(self, query: str, instruction: str | None = None) -> list[float]:
        """专门用于检索侧 Query 的向量化，根据配置自动补充任务 Instruct 前缀"""
        formatted = self.format_query_text(query, instruction=instruction)
        return await self.get_embedding(formatted)

    async def get_embedding(self, text: str) -> list[float]:
        """单条文本向量化"""
        res = await self.get_embeddings([text])
        return res[0]

    async def get_embeddings(self, texts: list[str]) -> list[list[float]]:
        """批量文本向量化（支持自动分批与指数退避重试）"""
        if not texts:
            return []
        if not self.is_configured:
            raise EmbeddingNotConfiguredError(
                "Embedding 未配置（需在全局配置【🧠 向量与检索】中填写 Embedding 模型与 API Base）"
            )

        cleaned_texts = [clean_embedding_text(t) for t in texts]
        all_embeddings: list[list[float]] = []

        # 按 batch_size 分片处理
        for i in range(0, len(cleaned_texts), self.batch_size):
            batch = cleaned_texts[i : i + self.batch_size]
            batch_embeddings = await self._embed_batch_with_retry(batch)
            all_embeddings.extend(batch_embeddings)

        return all_embeddings

    async def _embed_batch_with_retry(self, batch: list[str]) -> list[list[float]]:
        """带指数退避的单批次嵌入调用（每轮重试重读配置快照，支持热清空快速失败）。"""
        last_exception = None
        for attempt in range(self.max_retries):
            try:
                api_base = self.api_base
                model = self.model
                if not model or not api_base:
                    raise EmbeddingNotConfiguredError(
                        "Embedding 未配置（需在全局配置【🧠 向量与检索】中填写 Embedding 模型与 API Base）"
                    )
                response = await litellm.aembedding(
                    model=model,
                    input=batch,
                    api_base=api_base,
                    api_key=self.api_key or "sk-dummy",
                )
                # response.data 是一个列表，按 index 排序
                data = sorted(response.data, key=lambda x: x.get("index", 0))
                return [item["embedding"] for item in data]
            except (litellm.AuthenticationError, EmbeddingNotConfiguredError):
                raise
            except Exception as e:
                last_exception = e
                if attempt == self.max_retries - 1:
                    raise
                # 指数退避: 1s, 2s, 4s...
                await asyncio.sleep(2**attempt)

        raise last_exception or RuntimeError("Embedding failed after retries")


embedding_service = EmbeddingService()

__all__ = [
    "EmbeddingNotConfiguredError",
    "EmbeddingService",
    "clean_embedding_text",
    "embedding_service",
]
