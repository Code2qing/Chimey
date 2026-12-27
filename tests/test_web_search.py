from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agent import AgentService
from src.services.global_config import global_config_store
from src.services.llm_types import ResolvedLLMConfig
from src.services.tools import dispatch_tool_call
from src.services.tools.web_search import (
    BaseSearchProvider,
    DuckDuckGoSearchProvider,
    SearchResult,
    TavilySearchProvider,
    WebSearchResponse,
    WebSearchService,
    get_search_provider,
)


@pytest.mark.asyncio
async def test_tavily_provider_lifecycle_truncation_and_validation():
    """验证 Tavily 响应解析与截断、异常路径也关闭客户端以及缺少 API Key 报错。"""
    mock_client = AsyncMock()
    mock_client.search.return_value = {
        "answer": "这是 Tavily 生成的快速答案总结",
        "results": [
            {"title": "测试页面1", "url": "https://example.com/1", "content": "A" * 600},
            {"title": "测试页面2", "url": "https://example.com/2", "content": "短文本内容"},
        ],
    }

    with patch("src.services.tools.web_search.providers.tavily.AsyncTavilyClient", return_value=mock_client):
        provider = TavilySearchProvider(api_key="tvly-mock-key", max_content_length=100)
        res = await provider.search(query="最新技术动态", max_results=2)
        assert isinstance(res, WebSearchResponse) and res.provider == "tavily"
        assert res.answer_summary == "这是 Tavily 生成的快速答案总结"
        assert res.results[0].snippet.endswith("...") and len(res.results[0].snippet) == 103
        assert res.results[1].snippet == "短文本内容"
        mock_client.close.assert_awaited_once()

        # 异常路径仍关闭客户端
        mock_client.close.reset_mock()
        mock_client.search.side_effect = RuntimeError("tavily boom")
        with pytest.raises(RuntimeError, match="tavily boom"):
            await provider.search("test")
        mock_client.close.assert_awaited_once()

    global_config_store.override_for_test(tavily_api_key=None)
    with pytest.raises(ValueError, match="需要提供有效的 api_key"):
        TavilySearchProvider(api_key=None)


@pytest.mark.asyncio
async def test_ddg_provider_and_provider_factory_auto_fallback():
    """验证 DuckDuckGo 解析、auto 模式按 Key 自动切换以及未知服务商报错。"""
    fake_raw = [{"title": "DDG 结果 1", "href": "https://duckduckgo.com/1", "body": "正文内容摘要"}]
    with patch.object(DuckDuckGoSearchProvider, "_sync_search", return_value=fake_raw):
        res = await DuckDuckGoSearchProvider(timeout=5.0, max_content_length=300).search("python asyncio", max_results=1)
    assert res.provider == "duckduckgo" and len(res.results) == 1
    assert res.results[0].title == "DDG 结果 1" and res.results[0].url == "https://duckduckgo.com/1"

    global_config_store.override_for_test(tavily_api_key="tvly-test-key")
    with patch("src.services.tools.web_search.providers.tavily.AsyncTavilyClient"):
        assert isinstance(get_search_provider("auto"), TavilySearchProvider)

    global_config_store.override_for_test(tavily_api_key=None)
    assert isinstance(get_search_provider("auto"), DuckDuckGoSearchProvider)

    with pytest.raises(ValueError, match="未知的搜索服务商: 'non_existent'"):
        get_search_provider("non_existent")


@pytest.mark.asyncio
async def test_web_search_service_fallback():
    """验证 WebSearchService 主服务商失败时优雅降级至备用服务商。"""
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


@pytest.mark.asyncio
async def test_dispatch_tool_call_web_search():
    """验证 dispatch_tool_call 正确分发 web_search 并拦截空 query。"""
    mock_search_service = AsyncMock()
    mock_search_service.search.return_value = {
        "query": "deepseek v3",
        "provider": "tavily",
        "results": [{"title": "DeepSeek", "url": "https://deepseek.com", "snippet": "AI Model"}],
    }

    res = await dispatch_tool_call(
        session_factory=None,
        chat_id=123,
        func_name="web_search",
        args={"query": "deepseek v3", "max_results": 3},
        web_search_service=mock_search_service,
    )
    assert res["query"] == "deepseek v3" and len(res["results"]) == 1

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
    """验证 Agent 启用网络搜索时触发工具调用并注入 <untrusted_web_search_results> 沙箱标签。"""
    agent = AgentService(enable_web_search=True)
    llm_cfg = ResolvedLLMConfig(model="openai/gpt-4o", api_base="https://api.openai.com/v1", api_key="sk-test")

    tool_call_obj = MagicMock(id="call_web_123")
    tool_call_obj.function.name = "web_search"
    tool_call_obj.function.arguments = '{"query": "2026年最新人工智能新闻"}'
    first_resp = MagicMock(
        choices=[MagicMock(message=MagicMock(tool_calls=[tool_call_obj], to_dict=lambda: {"role": "assistant", "content": None}))],
        usage=MagicMock(prompt_tokens=15, completion_tokens=10),
    )
    second_resp = MagicMock(
        choices=[MagicMock(message=MagicMock(tool_calls=[], content="根据最新网络搜索结果，2026年AI取得了重大突破。"))],
        usage=MagicMock(prompt_tokens=30, completion_tokens=20),
    )
    mock_search_res = {
        "query": "2026年最新人工智能新闻",
        "provider": "tavily",
        "results": [{"title": "AI新闻", "url": "https://news.com", "snippet": "新闻摘要"}],
    }
    with (
        patch("src.services.agent.llm_complete", side_effect=[first_resp, second_resp]) as mock_acompletion,
        patch("src.services.tools.web_search.executor.WebSearchService.search", new=AsyncMock(return_value=mock_search_res)),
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
    tool_msg = next(m for m in mock_acompletion.call_args_list[1].args[0].messages if m.get("role") == "tool")
    assert tool_msg["name"] == "web_search"
    assert "<untrusted_web_search_results>" in tool_msg["content"]
    assert "</untrusted_web_search_results>" in tool_msg["content"]
