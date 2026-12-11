import asyncio
import logging

from ddgs import DDGS

from src.services.global_config import get_global_config
from src.services.tools.web_search.base import BaseSearchProvider, SearchResult, WebSearchResponse

logger = logging.getLogger("memoflow.tools.web_search.duckduckgo")


class DuckDuckGoSearchProvider(BaseSearchProvider):
    """DuckDuckGo 零成本无需 API Key 的搜索引擎 Provider"""

    name: str = "duckduckgo"

    def __init__(
        self,
        timeout: float | None = None,
        max_content_length: int | None = None,
    ):
        cfg = get_global_config()
        self.timeout = timeout if timeout is not None else cfg.web_search_timeout
        self.max_content_length = (
            max_content_length
            if max_content_length is not None
            else cfg.web_search_content_max_length
        )

    def _sync_search(self, query: str, max_results: int) -> list[dict]:
        with DDGS(timeout=self.timeout) as ddgs:
            # ddgs.text 返回 generator of dicts: [{'title': ..., 'href': ..., 'body': ...}, ...]
            raw_results = ddgs.text(query, max_results=max_results)
            return list(raw_results) if raw_results else []

    async def search(self, query: str, max_results: int = 5) -> WebSearchResponse:
        logger.info(
            "🦆 [DuckDuckGo Search] Query: %s | MaxResults: %d",
            query,
            max_results,
        )
        try:
            raw_results = await asyncio.wait_for(
                asyncio.to_thread(self._sync_search, query, max_results),
                timeout=self.timeout,
            )
        except TimeoutError:
            logger.warning("DuckDuckGo search timed out for query: %s", query)
            raise

        results: list[SearchResult] = []
        for item in raw_results:
            raw_body = item.get("body", "") or ""
            content_snippet = (
                raw_body[: self.max_content_length] + "..."
                if len(raw_body) > self.max_content_length
                else raw_body
            )
            results.append(
                SearchResult(
                    title=item.get("title") or "无标题",
                    url=item.get("href") or "",
                    snippet=content_snippet.strip(),
                )
            )

        return WebSearchResponse(
            query=query,
            provider=self.name,
            answer_summary=None,
            results=results,
        )
