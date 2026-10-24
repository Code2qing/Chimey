from src.services.tools.web_search.base import (
    BaseSearchProvider,
    SearchResult,
    WebSearchResponse,
)
from src.services.tools.web_search.executor import exec_web_search
from src.services.tools.web_search.factory import (
    PROVIDER_REGISTRY,
    WebSearchService,
    get_search_provider,
    register_search_provider,
)
from src.services.tools.web_search.providers.duckduckgo import DuckDuckGoSearchProvider
from src.services.tools.web_search.providers.tavily import TavilySearchProvider

__all__ = [
    "BaseSearchProvider",
    "SearchResult",
    "WebSearchResponse",
    "TavilySearchProvider",
    "DuckDuckGoSearchProvider",
    "PROVIDER_REGISTRY",
    "register_search_provider",
    "get_search_provider",
    "WebSearchService",
    "exec_web_search",
]
