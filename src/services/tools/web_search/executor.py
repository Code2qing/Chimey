from typing import Any

from src.services.tools.web_search.factory import WebSearchService


async def exec_web_search(
    query: str,
    max_results: int = 5,
    web_search_service: WebSearchService | None = None,
) -> dict[str, Any]:
    """执行网络搜索引擎检索"""
    service = web_search_service or WebSearchService()
    return await service.search(query=query, max_results=max_results)
