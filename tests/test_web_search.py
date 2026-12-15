from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agent import AgentService
from src.services.tools import dispatch_tool_call, get_tools_schema
from src.services.tools.web_search import (
    BaseSearchProvider,
    DuckDuckGoSearchProvider,
    SearchResult,
    TavilySearchProvider,
    WebSearchResponse,
    WebSearchService,
    get_search_provider,
    register_search_provider,
)


@pytest.mark.asyncio
async def test_tavily_provider_success():
    """测试 Tavily Provider 解析与响应封装"""
    mock_client = AsyncMock()
    mock_client.search.return_value = {
        "answer": "这是 Tavily 生成的快速答案总结",
        "results": [
            {
                "title": "测试页面1",
                "url": "https://example.com/1",
                "content": "A" * 600,  # 验证截断逻辑
            },
            {
                "title": "测试页面2",
                "url": "https://example.com/2",
                "content": "短文本内容",
            },
        ],
    }

    with patch(
        "src.services.tools.web_search.providers.tavily.AsyncTavilyClient",
        return_value=mock_client,
    ):
        provider = TavilySearchProvider(api_key="tvly-mock-key", max_content_length=100)
        res = await provider.search(query="最新技术动态", max_results=2)

        assert isinstance(res, WebSearchResponse)
        assert res.provider == "tavily"
        assert res.query == "最新技术动态"
        assert res.answer_summary == "这是 Tavily 生成的快速答案总结"
        assert len(res.results) == 2
        # 验证超长内容被截断并附加了省略号
        assert res.results[0].snippet.endswith("...")
        assert len(res.results[0].snippet) == 103  # 100 + "..."
        assert res.results[1].snippet == "短文本内容"
        mock_client.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_tavily_provider_closes_client_even_on_search_error():
    """TavilySearchProvider 按次创建并在异常/成功路径上确保关闭 AsyncTavilyClient。"""
    mock_client = AsyncMock()
    mock_client.search.side_effect = RuntimeError("tavily boom")
    with patch(
        "src.services.tools.web_search.providers.tavily.AsyncTavilyClient",
        return_value=mock_client,
    ):
        provider = TavilySearchProvider(api_key="tvly-test")
        with pytest.raises(RuntimeError, match="tavily boom"):
            await provider.search("test")

    mock_client.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_tavily_provider_no_key():
    """测试未配置 API Key 时实例化抛出异常"""
    from src.services.global_config import global_config_store

    global_config_store.override_for_test(tavily_api_key=None)
    with pytest.raises(ValueError, match="需要提供有效的 api_key"):
        TavilySearchProvider(api_key=None)


@pytest.mark.asyncio
async def test_duckduckgo_provider_success():
    """测试 DuckDuckGo Provider 解析与响应封装"""
    fake_raw_results = [
        {
            "title": "DDG 结果 1",
            "href": "https://duckduckgo.com/1",
            "body": "这是 DDG 返回的正文内容摘要",
        }
    ]

    with patch.object(DuckDuckGoSearchProvider, "_sync_search", return_value=fake_raw_results):
        provider = DuckDuckGoSearchProvider(timeout=5.0, max_content_length=300)
        res = await provider.search(query="python asyncio", max_results=1)

        assert isinstance(res, WebSearchResponse)
        assert res.provider == "duckduckgo"
        assert len(res.results) == 1
        assert res.results[0].title == "DDG 结果 1"
        assert res.results[0].url == "https://duckduckgo.com/1"
        assert res.results[0].snippet == "这是 DDG 返回的正文内容摘要"


def test_search_provider_registration_and_extension():
    """测试自定义搜索服务商的动态注册与扩展机制"""

    class CustomBraveProvider(BaseSearchProvider):
        name = "brave"

        async def search(self, query: str, max_results: int = 5) -> WebSearchResponse:
            return WebSearchResponse(
                query=query,
                provider=self.name,
                results=[
                    SearchResult(
                        title="Brave Result", url="https://brave.com", snippet="Brave test"
                    )
                ],
            )

    register_search_provider("brave", CustomBraveProvider)
    instance = get_search_provider("brave")
    assert isinstance(instance, CustomBraveProvider)
    assert instance.name == "brave"


def test_get_search_provider_auto_fallback():
    """测试 auto 模式下有无 Key 的自动切换"""
    from src.services.global_config import global_config_store

    global_config_store.override_for_test(tavily_api_key="tvly-test-key")
    with patch("src.services.tools.web_search.providers.tavily.AsyncTavilyClient"):
        provider = get_search_provider("auto")
        assert isinstance(provider, TavilySearchProvider)

    global_config_store.override_for_test(tavily_api_key=None)
    provider = get_search_provider("auto")
    assert isinstance(provider, DuckDuckGoSearchProvider)


def test_get_search_provider_unknown():
    """测试请求未知 provider 抛出 ValueError"""
    with pytest.raises(ValueError, match="未知的搜索服务商: 'non_existent'"):
        get_search_provider("non_existent")


@pytest.mark.asyncio
async def test_web_search_service_fallback():
    """测试 WebSearchService 主服务商失败时自动向备用服务商优雅降级"""
    mock_primary = AsyncMock(spec=BaseSearchProvider)
    mock_primary.name = "tavily"
    mock_primary.search.side_effect = RuntimeError("Tavily 额度用尽或网络中断")

    mock_fallback = AsyncMock(spec=BaseSearchProvider)
    mock_fallback.name = "duckduckgo"
    mock_fallback.search.return_value = WebSearchResponse(
        query="降级测试",
        provider="duckduckgo",
        results=[SearchResult(title="备用结果", url="https://ddg.com", snippet="备用内容")],
    )

    service = WebSearchService(primary_provider=mock_primary, fallback_provider=mock_fallback)
    result = await service.search(query="降级测试", max_results=3)

    assert result["provider"] == "duckduckgo"
    assert "已自动切换至备用引擎" in result["notice"]
    assert len(result["results"]) == 1
    mock_primary.search.assert_awaited_once()
    mock_fallback.search.assert_awaited_once()


def test_get_tools_schema_switch():
    """测试根据配置动态暴露 web_search 工具"""
    schema_without_search = get_tools_schema(enable_web_search=False)
    names_without = [t["function"]["name"] for t in schema_without_search]
    assert "web_search" not in names_without

    schema_with_search = get_tools_schema(enable_web_search=True)
    names_with = [t["function"]["name"] for t in schema_with_search]
    assert "web_search" in names_with


@pytest.mark.asyncio
async def test_dispatch_tool_call_web_search():
    """测试 dispatch_tool_call 正确分发并拦截空 query"""
    mock_search_service = AsyncMock()
    mock_search_service.search.return_value = {
        "query": "deepseek v3",
        "provider": "tavily",
        "results": [{"title": "DeepSeek", "url": "https://deepseek.com", "snippet": "AI Model"}],
    }

    # 1. 成功调用
    res = await dispatch_tool_call(
        session_factory=None,
        chat_id=123,
        func_name="web_search",
        args={"query": "deepseek v3", "max_results": 3},
        web_search_service=mock_search_service,
    )
    assert res["query"] == "deepseek v3"
    assert len(res["results"]) == 1

    # 2. 空 query 防呆
    empty_res = await dispatch_tool_call(
        session_factory=None,
        chat_id=123,
        func_name="web_search",
        args={"query": "   "},
        web_search_service=mock_search_service,
    )
    assert "不能为空" in empty_res["error"]


@pytest.mark.asyncio
async def test_agent_with_web_search_flow():
    """测试 Agent 在启用网络搜索时触发工具调用与安全沙箱隔离标签注入"""
    from src.services.llm_types import ResolvedLLMConfig

    agent = AgentService(enable_web_search=True)
    llm_cfg = ResolvedLLMConfig(
        model="openai/gpt-4o",
        api_base="https://api.openai.com/v1",
        api_key="sk-test",
    )

    # 模拟第一轮：LLM 请求调用 web_search
    tool_call_obj = MagicMock()
    tool_call_obj.id = "call_web_123"
    tool_call_obj.function.name = "web_search"
    tool_call_obj.function.arguments = '{"query": "2026年最新人工智能新闻"}'

    first_resp = MagicMock()
    first_resp.choices = [
        MagicMock(
            message=MagicMock(
                tool_calls=[tool_call_obj], to_dict=lambda: {"role": "assistant", "content": None}
            )
        )
    ]
    first_resp.usage = MagicMock(prompt_tokens=15, completion_tokens=10)

    # 模拟第二轮：LLM 给出最终作答
    second_resp = MagicMock()
    second_resp.choices = [
        MagicMock(
            message=MagicMock(
                tool_calls=[], content="根据最新网络搜索结果，2026年AI取得了重大突破。"
            )
        )
    ]
    second_resp.usage = MagicMock(prompt_tokens=30, completion_tokens=20)

    mock_search_res = {
        "query": "2026年最新人工智能新闻",
        "provider": "tavily",
        "results": [{"title": "AI新闻", "url": "https://news.com", "snippet": "新闻摘要"}],
    }
    with (
        patch("src.services.agent.llm_complete", side_effect=[first_resp, second_resp]) as mock_acompletion,
        patch(
            "src.services.tools.web_search.executor.WebSearchService.search",
            new=AsyncMock(return_value=mock_search_res),
        ),
    ):
        reply = await agent.chat(
            session_factory=MagicMock(),
            chat_id=-100123456,
            chat_title="测试技术群",
            timezone_str="Asia/Shanghai",
            user_query="请帮我搜一下最新的AI新闻",
            recent_context=[],
            llm_config=llm_cfg,
        )

        assert "重大突破" in reply
        # 验证第二轮调用时，传递的消息列表中包含了 <untrusted_web_search_results> 标签
        second_call_messages = mock_acompletion.call_args_list[1].args[0].messages
        tool_msg = next(m for m in second_call_messages if m.get("role") == "tool")
        assert tool_msg["name"] == "web_search"
        assert "<untrusted_web_search_results>" in tool_msg["content"]
        assert "</untrusted_web_search_results>" in tool_msg["content"]
