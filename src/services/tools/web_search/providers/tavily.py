import asyncio
import logging

from tavily import AsyncTavilyClient

from src.config import settings
from src.services.tools.web_search.base import BaseSearchProvider, SearchResult, WebSearchResponse

logger = logging.getLogger("memoflow.tools.web_search.tavily")


class TavilySearchProvider(BaseSearchProvider):
    """Tavily AI 专为大语言模型打造的搜索引擎 Provider"""

    name: str = "tavily"

    def __init__(
        self,
        api_key: str | None = None,
        timeout: float = 8.0,
        max_content_length: int = 500,
    ):
        self.api_key = api_key or settings.TAVILY_API_KEY
        self.timeout = timeout or settings.WEB_SEARCH_TIMEOUT
        self.max_content_length = max_content_length or settings.WEB_SEARCH_CONTENT_MAX_LENGTH

        if not self.api_key:
            raise ValueError("TavilySearchProvider 需要提供有效的 api_key")

    async def search(self, query: str, max_results: int = 5) -> WebSearchResponse:
        logger.info(
            "🔎 [Tavily Search] Query: %s | MaxResults: %d",
            query,
            max_results,
        )
        client = AsyncTavilyClient(api_key=self.api_key)
        try:
            response = await asyncio.wait_for(
                client.search(
                    query=query,
                    max_results=max_results,
                    search_depth="basic",
                    include_answer=True,
                ),
                timeout=self.timeout,
            )
        finally:
            await client.close()

        results: list[SearchResult] = []
        for item in response.get("results", []):
            raw_content = item.get("content", "") or ""
            content_snippet = (
                raw_content[: self.max_content_length] + "..."
                if len(raw_content) > self.max_content_length
                else raw_content
            )
            results.append(
                SearchResult(
                    title=item.get("title") or "无标题",
                    url=item.get("url") or "",
                    snippet=content_snippet.strip(),
                )
            )

        return WebSearchResponse(
            query=query,
            provider=self.name,
            answer_summary=response.get("answer"),
            results=results,
        )
