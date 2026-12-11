import logging
from typing import Any

from src.services.global_config import get_global_config
from src.services.tools.web_search.base import BaseSearchProvider, WebSearchResponse
from src.services.tools.web_search.providers.duckduckgo import DuckDuckGoSearchProvider
from src.services.tools.web_search.providers.tavily import TavilySearchProvider

logger = logging.getLogger("memoflow.tools.web_search.factory")

# 搜索引擎 Provider 注册表，支持未来任意扩展第三方服务商
PROVIDER_REGISTRY: dict[str, type[BaseSearchProvider]] = {
    "tavily": TavilySearchProvider,
    "duckduckgo": DuckDuckGoSearchProvider,
}


def register_search_provider(name: str, provider_cls: type[BaseSearchProvider]) -> None:
    """注册新的搜索引擎 Provider（扩展点）

    示例：
        class SerperSearchProvider(BaseSearchProvider):
            ...
        register_search_provider("serper", SerperSearchProvider)
    """
    PROVIDER_REGISTRY[name.lower()] = provider_cls
    logger.info("Registered web search provider: %s (%s)", name, provider_cls.__name__)


def get_search_provider(
    provider_type: str | None = None,
    **kwargs: Any,
) -> BaseSearchProvider:
    """根据配置或指定类型创建搜索引擎 Provider 实例

    Args:
        provider_type: 指定服务商名称 (auto, tavily, duckduckgo 或已注册的扩展)
        **kwargs: 透传给 Provider 构造函数的参数

    Returns:
        实现了 BaseSearchProvider 的实例
    """
    cfg = get_global_config()
    target = (provider_type or cfg.web_search_provider or "auto").lower()

    if target == "auto":
        # 智能策略：若配置了 Tavily Key 则优先使用 Tavily，否则降级到无需 Key 的 DuckDuckGo
        if cfg.tavily_api_key:
            target = "tavily"
        else:
            target = "duckduckgo"

    provider_cls = PROVIDER_REGISTRY.get(target)
    if not provider_cls:
        available = ", ".join(list(PROVIDER_REGISTRY.keys()) + ["auto"])
        raise ValueError(f"未知的搜索服务商: '{target}'。当前可用服务商: [{available}]")

    return provider_cls(**kwargs)


class WebSearchService:
    """网络搜索核心服务类，支持多服务商容灾与优雅降级"""

    def __init__(
        self,
        primary_provider: BaseSearchProvider | None = None,
        fallback_provider: BaseSearchProvider | None = None,
    ):
        self.primary_provider = primary_provider
        self.fallback_provider = fallback_provider

    def _resolve_providers(self) -> tuple[BaseSearchProvider, BaseSearchProvider | None]:
        """若构造时显式注入了 Provider 则沿用之；否则每次按最新全局配置动态构建，实现热生效。"""
        primary = self.primary_provider if self.primary_provider is not None else get_search_provider()
        if self.fallback_provider is not None:
            return primary, self.fallback_provider
        fallback = DuckDuckGoSearchProvider() if primary.name == "tavily" else None
        return primary, fallback

    async def search(
        self,
        query: str,
        max_results: int | None = None,
    ) -> dict[str, Any]:
        """执行网络检索，若主 Provider 异常且存在备用 Provider 时自动故障转移降级"""
        primary, fallback = self._resolve_providers()
        limit = max_results or get_global_config().web_search_max_results

        # 1. 尝试主 Provider
        try:
            resp: WebSearchResponse = await primary.search(
                query=query, max_results=limit
            )
            return resp.to_dict()
        except Exception as primary_exc:
            logger.warning(
                "⚠️ 主搜索服务商 (%s) 执行失败: %s",
                primary.name,
                primary_exc,
            )

            # 2. 若存在不同于主 Provider 的备用 Provider，尝试容灾降级
            if fallback and fallback.name != primary.name:
                logger.info(
                    "🔄 自动故障转移至备用搜索服务商 (%s)...",
                    fallback.name,
                )
                try:
                    fallback_resp = await fallback.search(
                        query=query, max_results=limit
                    )
                    result_dict = fallback_resp.to_dict()
                    result_dict["notice"] = (
                        f"主搜索引擎 ({primary.name}) 暂时不可用，已自动切换至备用引擎 ({fallback.name})。"
                    )
                    return result_dict
                except Exception as fallback_exc:
                    logger.error(
                        "❌ 备用搜索服务商 (%s) 执行亦失败: %s",
                        fallback.name,
                        fallback_exc,
                    )
                    raise fallback_exc

            # 无备用或降级失败，抛出原异常
            raise primary_exc


web_search_service = WebSearchService()

__all__ = [
    "PROVIDER_REGISTRY",
    "WebSearchService",
    "get_search_provider",
    "register_search_provider",
    "web_search_service",
]
