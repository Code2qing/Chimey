from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agent import AgentService
from src.services.tools import dispatch_tool_call, get_tools_schema
from src.services.web_fetch import WebFetchService


@pytest.mark.asyncio
async def test_web_fetch_service_success():
    """测试 WebFetchService 正常抓取网页正文并返回 Markdown 结果"""
    fake_extract_result = {
        "url": "https://example.com/blog/ai-trends",
        "content": "# AI Trends in 2026\n\nAgent workflows and reasoning models are advancing rapidly.",
    }

    with patch.object(WebFetchService, "_sync_extract", return_value=fake_extract_result):
        service = WebFetchService(timeout=5.0, default_max_length=5000)
        res = await service.fetch(url="https://example.com/blog/ai-trends")

        assert res["url"] == "https://example.com/blog/ai-trends"
        assert "# AI Trends in 2026" in res["content"]
        assert res["truncated"] is False
        assert res["total_length"] == len(fake_extract_result["content"])


@pytest.mark.asyncio
async def test_web_fetch_service_truncation():
    """测试 WebFetchService 对超长正文的截断逻辑与标记"""
    long_content = "A" * 1000
    fake_extract_result = {
        "url": "https://example.com/long-page",
        "content": long_content,
    }

    with patch.object(WebFetchService, "_sync_extract", return_value=fake_extract_result):
        service = WebFetchService(timeout=5.0)
        res = await service.fetch(url="https://example.com/long-page", max_length=100)

        assert res["url"] == "https://example.com/long-page"
        assert res["truncated"] is True
        assert res["total_length"] == 1000
        assert res["content"].startswith("A" * 100)
        assert "[内容已截断，共 1000 字符]" in res["content"]


@pytest.mark.asyncio
async def test_web_fetch_service_max_length_safeguard():
    """测试系统配置的最大长度作为硬保底上限，模型传入超出上限的值时被强制截断收敛"""
    long_content = "B" * 2000
    fake_extract_result = {
        "url": "https://example.com/hard-ceiling",
        "content": long_content,
    }

    with patch.object(WebFetchService, "_sync_extract", return_value=fake_extract_result):
        # 配置硬保底上限为 500
        service = WebFetchService(timeout=5.0, default_max_length=500)

        # 1. 模型传入过大的 max_length (如 1500)，必须被强制收敛到保底上限 500
        res_large = await service.fetch(url="https://example.com/hard-ceiling", max_length=1500)
        assert res_large["truncated"] is True
        assert res_large["content"].startswith("B" * 500)
        assert not res_large["content"].startswith("B" * 501)
        assert "[内容已截断，共 2000 字符]" in res_large["content"]

        # 2. 模型传入比保底上限更小的值 (如 200)，允许按更严格的 200 截断
        res_small = await service.fetch(url="https://example.com/hard-ceiling", max_length=200)
        assert res_small["truncated"] is True
        assert res_small["content"].startswith("B" * 200)
        assert not res_small["content"].startswith("B" * 201)

        # 3. 模型传入非正数 (如 0 或 -10)，自动回退到保底上限 500
        res_negative = await service.fetch(url="https://example.com/hard-ceiling", max_length=-10)
        assert res_negative["truncated"] is True
        assert res_negative["content"].startswith("B" * 500)


@pytest.mark.asyncio
async def test_web_fetch_service_invalid_url():
    """测试 WebFetchService 校验非法 URL 协议前缀"""
    service = WebFetchService()
    res = await service.fetch(url="ftp://malicious.com/secret")
    assert "error" in res
    assert "http:// 或 https://" in res["error"]

    res_empty = await service.fetch(url="   ")
    assert "error" in res_empty
    assert "不能为空" in res_empty["error"]


@pytest.mark.asyncio
async def test_web_fetch_service_error_handling():
    """测试 WebFetchService 捕获下游异常并返回错误提示字典"""
    with patch.object(WebFetchService, "_sync_extract", side_effect=RuntimeError("HTTP 404 Not Found")):
        service = WebFetchService()
        res = await service.fetch(url="https://example.com/not-found")
        assert "error" in res
        assert "网页抓取失败" in res["error"]
        assert "HTTP 404 Not Found" in res["error"]


@pytest.mark.asyncio
async def test_web_fetch_service_timeout():
    """测试 WebFetchService 超时处理机制"""
    def slow_extract(*args, **kwargs):
        import time
        time.sleep(0.5)
        return {"url": "https://example.com/timeout", "content": "slow"}

    with patch.object(WebFetchService, "_sync_extract", side_effect=slow_extract):
        service = WebFetchService(timeout=0.05)
        res = await service.fetch(url="https://example.com/timeout")
        assert "error" in res
        assert "超时" in res["error"]


def test_get_tools_schema_includes_web_fetch():
    """测试根据配置动态暴露 web_fetch 工具"""
    schema_without = get_tools_schema(enable_web_search=False)
    names_without = [t["function"]["name"] for t in schema_without]
    assert "web_fetch" not in names_without

    schema_with = get_tools_schema(enable_web_search=True)
    names_with = [t["function"]["name"] for t in schema_with]
    assert "web_fetch" in names_with
    assert "web_search" in names_with

    # 验证 web_fetch schema 定义属性
    fetch_tool = next(t for t in schema_with if t["function"]["name"] == "web_fetch")
    params = fetch_tool["function"]["parameters"]
    assert "url" in params["properties"]
    assert "max_length" in params["properties"]
    assert "url" in params["required"]


@pytest.mark.asyncio
async def test_dispatch_tool_call_web_fetch():
    """测试 dispatch_tool_call 正确分发并拦截空 url"""
    mock_fetch_service = AsyncMock()
    mock_fetch_service.fetch.return_value = {
        "url": "https://example.com/doc",
        "content": "# Document",
        "truncated": False,
        "total_length": 10,
    }

    # 1. 成功调用
    res = await dispatch_tool_call(
        session=AsyncMock(),
        chat_id=123,
        func_name="web_fetch",
        args={"url": "https://example.com/doc", "max_length": 2000},
        web_fetch_service=mock_fetch_service,
    )
    assert res["url"] == "https://example.com/doc"
    assert res["content"] == "# Document"
    mock_fetch_service.fetch.assert_awaited_once_with(url="https://example.com/doc", max_length=2000)

    # 2. 空 url 防呆
    empty_res = await dispatch_tool_call(
        session=AsyncMock(),
        chat_id=123,
        func_name="web_fetch",
        args={"url": "   "},
        web_fetch_service=mock_fetch_service,
    )
    assert "不能为空" in empty_res["error"]


@pytest.mark.asyncio
async def test_agent_with_web_fetch_flow():
    """测试 Agent 在调用 web_fetch 时将结果注入安全沙箱隔离标签并生成回答"""
    mock_fetch_service = AsyncMock()
    mock_fetch_service.fetch.return_value = {
        "url": "https://docs.python.org/3/whatsnew/3.14.html",
        "content": "Python 3.14 includes template strings and interpreter performance improvements.",
        "truncated": False,
        "total_length": 80,
    }

    agent = AgentService(
        model="openai/gpt-4o",
        enable_web_search=True,
        web_fetch_service=mock_fetch_service,
    )

    tool_call_obj = MagicMock()
    tool_call_obj.id = "call_fetch_123"
    tool_call_obj.function.name = "web_fetch"
    tool_call_obj.function.arguments = '{"url": "https://docs.python.org/3/whatsnew/3.14.html"}'

    first_resp = MagicMock()
    first_resp.choices = [
        MagicMock(message=MagicMock(tool_calls=[tool_call_obj], to_dict=lambda: {"role": "assistant", "content": None}))
    ]
    first_resp.usage = MagicMock(prompt_tokens=20, completion_tokens=10)

    second_resp = MagicMock()
    second_resp.choices = [
        MagicMock(message=MagicMock(tool_calls=[], content="根据官方文档，Python 3.14 带来了模板字符串和解释器性能改进。"))
    ]
    second_resp.usage = MagicMock(prompt_tokens=40, completion_tokens=25)

    with patch("litellm.acompletion", side_effect=[first_resp, second_resp]) as mock_acompletion:
        reply = await agent.chat(
            session=AsyncMock(),
            chat_id=-100123456,
            chat_title="Python 技术群",
            timezone_str="Asia/Shanghai",
            user_query="请帮我看看这个网页的内容：https://docs.python.org/3/whatsnew/3.14.html",
            recent_context=[],
        )

        assert "Python 3.14" in reply
        second_call_messages = mock_acompletion.call_args_list[1][1]["messages"]
        tool_msg = next(m for m in second_call_messages if m.get("role") == "tool")
        assert tool_msg["name"] == "web_fetch"
        assert "<untrusted_web_search_results>" in tool_msg["content"]
        assert "</untrusted_web_search_results>" in tool_msg["content"]
