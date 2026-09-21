from abc import ABC, abstractmethod
from typing import Any

from pydantic import BaseModel, Field


class SearchResult(BaseModel):
    """单个搜索结果项"""

    title: str
    url: str
    snippet: str


class WebSearchResponse(BaseModel):
    """规范化网络搜索响应结构"""

    query: str
    provider: str
    answer_summary: str | None = None
    results: list[SearchResult] = Field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "query": self.query,
            "provider": self.provider,
            "answer_summary": self.answer_summary,
            "results": [r.model_dump() for r in self.results],
        }


class BaseSearchProvider(ABC):
    """搜索引擎 Provider 抽象基类，用于规范所有搜索服务商的统一接入标准"""

    name: str = "base"

    @abstractmethod
    async def search(self, query: str, max_results: int = 5) -> WebSearchResponse:
        """执行异步检索

        Args:
            query: 搜索关键词或短语
            max_results: 检索结果数量上限

        Returns:
            统一规范的 WebSearchResponse 对象
        """
        pass
