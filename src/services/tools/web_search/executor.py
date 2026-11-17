from typing import Any

from src.services.tools.web_search.factory import WebSearchService
from src.services.tools.web_search.factory import web_search_service as default_web_search_service


async def exec_web_search(
    query: str,
    max_results: int = 5,
    web_search_service: WebSearchService = default_web_search_service,
) -> dict[str, Any]:
    """执行网络搜索引擎检索"""
    return await web_search_service.search(query=query, max_results=max_results)
