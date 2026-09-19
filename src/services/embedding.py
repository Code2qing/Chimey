import asyncio
import re

import litellm

from src.config import settings


def clean_embedding_text(text: str) -> str:
    """清理多余空白与连续换行符，避免无效 Token 浪费"""
    if not text:
        return " "
    # 将多个连续空白或换行符压缩为单个空格
    cleaned = re.sub(r"\s+", " ", text).strip()
    return cleaned if cleaned else " "


class EmbeddingService:
    """标准 OpenAI 兼容协议的向量嵌入服务"""

    def __init__(
        self,
        model: str = settings.EMBEDDING_MODEL,
        api_base: str = settings.EMBEDDING_API_BASE,
        api_key: str = settings.EMBEDDING_API_KEY,
        dimensions: int = settings.EMBEDDING_DIMENSIONS,
        batch_size: int = 32,
        max_retries: int = 3,
    ):
        if "/" not in model and api_base:
            model = f"openai/{model}"

        self.model = model
        self.api_base = api_base
        self.api_key = api_key
        self.dimensions = dimensions
        self.batch_size = batch_size
        self.max_retries = max_retries

    async def get_embedding(self, text: str) -> list[float]:
        """单条文本向量化"""
        res = await self.get_embeddings([text])
        return res[0]

    async def get_embeddings(self, texts: list[str]) -> list[list[float]]:
        """批量文本向量化（支持自动分批与指数退避重试）"""
        if not texts:
            return []

        cleaned_texts = [clean_embedding_text(t) for t in texts]
        all_embeddings: list[list[float]] = []

        # 按 batch_size 分片处理
        for i in range(0, len(cleaned_texts), self.batch_size):
            batch = cleaned_texts[i : i + self.batch_size]
            batch_embeddings = await self._embed_batch_with_retry(batch)
            all_embeddings.extend(batch_embeddings)

        return all_embeddings

    async def _embed_batch_with_retry(self, batch: list[str]) -> list[list[float]]:
        """带指数退避的单批次嵌入调用"""
        last_exception = None
        for attempt in range(self.max_retries):
            try:
                response = await litellm.aembedding(
                    model=self.model,
                    input=batch,
                    api_base=self.api_base,
                    api_key=self.api_key or "sk-dummy",
                )
                # response.data 是一个列表，按 index 排序
                data = sorted(response.data, key=lambda x: x.get("index", 0))
                return [item["embedding"] for item in data]
            except Exception as e:
                last_exception = e
                if attempt == self.max_retries - 1:
                    raise last_exception
                # 指数退避: 1s, 2s, 4s...
                await asyncio.sleep(2**attempt)

        raise last_exception or RuntimeError("Embedding failed after retries")
