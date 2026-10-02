from src.services.web_fetch import WebFetchService
from src.services.web_search.base import (
    BaseSearchProvider,
    SearchResult,
    WebSearchResponse,
)
from src.services.web_search.factory import (
    PROVIDER_REGISTRY,
    WebSearchService,
    get_search_provider,
    register_search_provider,
)
from src.services.web_search.providers.duckduckgo import DuckDuckGoSearchProvider
from src.services.web_search.providers.tavily import TavilySearchProvider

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
    "WebFetchService",
]
