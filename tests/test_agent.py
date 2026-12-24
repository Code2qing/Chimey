from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agent import AgentService
from src.services.billing import LLMCallUsage
from src.services.llm_types import ResolvedLLMConfig, ResolvedVisionConfig
from src.services.vision import VisionResult
from tests.conftest import FakeSessionFactory


def _llm_cfg(**overrides) -> ResolvedLLMConfig:
    defaults = {
        "model": "openai/deepseek-chat",
        "api_base": "https://api.deepseek.com/v1",
        "api_key": "sk-test",
    }
    defaults.update(overrides)
    return ResolvedLLMConfig(**defaults)


@pytest.mark.asyncio
async def test_agent_early_exit_without_tools():
    session_factory = FakeSessionFactory(AsyncMock())

    # 模拟 LiteLLM 一次性直接返回文本回复，不触发工具调用
    choice_mock = MagicMock()
    choice_mock.message.tool_calls = None
    choice_mock.message.content = "今天天气很好。"
    choice_mock.message.to_dict.return_value = {"role": "assistant", "content": "今天天气很好。"}

    fake_response = MagicMock(choices=[choice_mock])

    with patch("src.services.agent.llm_complete", new=AsyncMock(return_value=fake_response)) as mock_litellm:
        agent = AgentService()
        reply = await agent.chat(
            session_factory=session_factory,
            chat_id=123,
            chat_title="Test Chat",
            timezone_str="Asia/Shanghai",
            user_query="你好呀",
            recent_context=[],
            llm_config=_llm_cfg(),
            bot_name="MyCustomBot",
        )

        assert reply == "今天天气很好。"
        assert mock_litellm.call_count == 1

        # 检查传入 system prompt 是否包含分层静态规则与群元信息，且不包含动态时间；时间落在独立 user 消息中
        sent_messages = mock_litellm.call_args.args[0].messages
        system_content = sent_messages[0]["content"]
        user_messages = [m for m in sent_messages if m.get("role") == "user"]
        time_msg = user_messages[-2]
        assert "dedicated AI memory groupmate" in system_content
        assert "Assistant name: MyCustomBot" in system_content
        assert "Group: Test Chat (ID: 123)" in system_content
        assert "Asia/Shanghai" in system_content
        assert "No architecture or engineering disclosure" in system_content
        assert time_msg["role"] == "user"
        assert "Current system time:" in time_msg["content"]
        assert "Asia/Shanghai" in time_msg["content"]
        assert "UTC+08:00" in time_msg["content"]


@pytest.mark.asyncio
async def test_agent_sender_identity_prefix():
    """测试当前提问消息是否正确拼接了时间戳、发送人姓名、用户名与不可变 User ID"""
    session_factory = FakeSessionFactory(AsyncMock())

    choice_mock = MagicMock()
    choice_mock.message.tool_calls = None
    choice_mock.message.content = "张三你好！"
    choice_mock.message.to_dict.return_value = {"role": "assistant", "content": "张三你好！"}
    fake_response = MagicMock(choices=[choice_mock])

    with patch("src.services.agent.llm_complete", new=AsyncMock(return_value=fake_response)) as mock_litellm:
        agent = AgentService()
        await agent.chat(
            session_factory=session_factory,
            chat_id=123,
            chat_title="Test Chat",
            timezone_str="Asia/Shanghai",
            user_query="我昨天说了什么？",
            recent_context=[],
            llm_config=_llm_cfg(),
            sender_name="张三",
        )

        sent_messages = mock_litellm.call_args.args[0].messages
        user_msg = [m for m in sent_messages if m.get("role") == "user"][-1]
        # 验证发送给大模型的 user 消息内容带有与历史工作记忆严格对齐的格式：[时间] 发言人: 内容
        assert "张三: 我昨天说了什么？" in user_msg["content"]
        assert user_msg["content"].startswith("[")


@pytest.mark.asyncio
async def test_agent_message_id_and_reply_pointer():
    """测试提问消息注入 [message_id: ...] 与 [reply_to: ...] 指针"""
    session_factory = FakeSessionFactory(AsyncMock())

    choice_mock = MagicMock()
    choice_mock.message.tool_calls = None
    choice_mock.message.content = "这家店非常正宗！"
    choice_mock.message.to_dict.return_value = {"role": "assistant", "content": "这家店非常正宗！"}
    fake_response = MagicMock(choices=[choice_mock])

    with patch("src.services.agent.llm_complete", new=AsyncMock(return_value=fake_response)) as mock_litellm:
        agent = AgentService()
        await agent.chat(
            session_factory=session_factory,
            chat_id=123,
            chat_title="Test Chat",
            timezone_str="Asia/Shanghai",
            user_query="这家店怎么样？",
            recent_context=[],
            llm_config=_llm_cfg(),
            sender_name="Dave",
            current_message_id=9099,
            quoted_message_info={
                "message_id": 9050,
                "speaker": "Bob",
                "quote_text": "日料店",
            },
        )

        sent_messages = mock_litellm.call_args.args[0].messages
        user_msg = [m for m in sent_messages if m.get("role") == "user"][-1]
        content = user_msg["content"]

        # 验证消息头包含 message_id 与 reply_to (含 quote)
        assert "[message_id: 9099]" in content
        assert 'Dave: [reply_to: 9050 (Bob): "日料店"] 这家店怎么样？' in content


@pytest.mark.asyncio
async def test_agent_react_tool_calling_loop():
    session_factory = FakeSessionFactory(AsyncMock())

    # 轮次 1：LLM 生成 tool_calls 要求执行 search_chat_history
    tool_call_mock = MagicMock()
    tool_call_mock.id = "call_abc123"
    tool_call_mock.function.name = "search_chat_history"
    tool_call_mock.function.arguments = (
        '{"start_time": "2026-09-17T00:00:00+08:00", "end_time": "2026-09-17T23:59:59+08:00"}'
    )

    choice1 = MagicMock()
    choice1.message.tool_calls = [tool_call_mock]
    choice1.message.to_dict.return_value = {
        "role": "assistant",
        "tool_calls": [{"id": "call_abc123", "function": {"name": "search_chat_history"}}],
    }
    response1 = MagicMock(choices=[choice1])

    # 轮次 2：拿到工具执行结果后，LLM 输出最终结论
    choice2 = MagicMock()
    choice2.message.tool_calls = None
    choice2.message.content = "昨天张三讨论了关于 PostgreSQL 向量库的选型。"
    choice2.message.to_dict.return_value = {"role": "assistant", "content": choice2.message.content}
    response2 = MagicMock(choices=[choice2])

    with patch(
        "src.services.agent.llm_complete", new=AsyncMock(side_effect=[response1, response2])
    ) as mock_litellm:
        with patch(
            "src.services.agent.dispatch_tool_call",
            new=AsyncMock(return_value=[{"speaker": "张三", "text": "PostgreSQL 向量库不错"}]),
        ) as mock_dispatch:
            agent = AgentService()
            reply = await agent.chat(
                session_factory=session_factory,
                chat_id=123,
                chat_title="Test Chat",
                timezone_str="Asia/Shanghai",
                user_query="昨天张三说了什么？",
                recent_context=[],
                llm_config=_llm_cfg(),
            )

            assert reply == "昨天张三讨论了关于 PostgreSQL 向量库的选型。"
            assert mock_litellm.call_count == 2
            mock_dispatch.assert_called_once()

            # 验证工具返回的结果是否被 <untrusted_chat_history> 安全沙箱包裹
            call2_messages = mock_litellm.call_args_list[1].args[0].messages
            tool_msg = [m for m in call2_messages if m.get("role") == "tool"][0]
            assert "<untrusted_chat_history>" in tool_msg["content"]
            assert "</untrusted_chat_history>" in tool_msg["content"]


@pytest.mark.asyncio
async def test_agent_tool_error_resilience():
    """容灾测试：当工具执行中途抛出异常时，Agent 沙箱捕获错误并不崩溃，允许模型继续总结回复"""
    session_factory = FakeSessionFactory(AsyncMock())

    tool_call_mock = MagicMock()
    tool_call_mock.id = "call_err"
    tool_call_mock.function.name = "search_episodic_memory"
    tool_call_mock.function.arguments = '{"query": "测试异常"}'

    choice1 = MagicMock()
    choice1.message.tool_calls = [tool_call_mock]
    choice1.message.to_dict.return_value = {
        "role": "assistant",
        "tool_calls": [{"id": "call_err", "function": {"name": "search_episodic_memory"}}],
    }
    response1 = MagicMock(choices=[choice1])

    choice2 = MagicMock()
    choice2.message.tool_calls = None
    choice2.message.content = "抱歉，检索暂时出现波动，但群里讨论很少。"
    choice2.message.to_dict.return_value = {"role": "assistant", "content": choice2.message.content}
    response2 = MagicMock(choices=[choice2])

    with patch("src.services.agent.llm_complete", new=AsyncMock(side_effect=[response1, response2])):
        # 模拟工具执行抛出未捕获的严重异常
        with patch(
            "src.services.agent.dispatch_tool_call",
            side_effect=Exception("Database connection timeout"),
        ):
            agent = AgentService()
            reply = await agent.chat(
                session_factory=session_factory,
                chat_id=123,
                chat_title="Test Chat",
                timezone_str="Asia/Shanghai",
                user_query="帮我查下记忆",
                recent_context=[],
                llm_config=_llm_cfg(),
            )
            # 对话没有被中断，成功返回模型降级后的回复
            assert reply == "抱歉，检索暂时出现波动，但群里讨论很少。"


@pytest.mark.asyncio
async def test_agent_assistant_role_in_context():
    """测试当上下文包含机器人自身历史消息 (role=assistant) 时，原生保留且不包裹 untrusted 标签"""
    session_factory = FakeSessionFactory(AsyncMock())

    choice_mock = MagicMock()
    choice_mock.message.tool_calls = None
    choice_mock.message.content = "第二点是指..."
    choice_mock.message.to_dict.return_value = {"role": "assistant", "content": "第二点是指..."}
    fake_response = MagicMock(choices=[choice_mock])

    recent_context = [
        {"role": "user", "content": "[2026-09-18 10:00:00] Alice: 请列出方案"},
        {"role": "assistant", "content": "方案如下：1.方案A 2.方案B"},
    ]

    with patch("src.services.agent.llm_complete", new=AsyncMock(return_value=fake_response)) as mock_litellm:
        agent = AgentService()
        reply = await agent.chat(
            session_factory=session_factory,
            chat_id=123,
            chat_title="Test Chat",
            timezone_str="Asia/Shanghai",
            user_query="第二点具体展开讲讲",
            recent_context=recent_context,
            llm_config=_llm_cfg(),
            sender_name="Alice",
        )

        assert reply == "第二点是指..."
        sent_messages = mock_litellm.call_args.args[0].messages

        # 检查上下文：0=system，1=user(untrusted 历史)，2=assistant(不带 untrusted)，3=user(运行时时间)，4=当前 user query
        assert sent_messages[0]["role"] == "system"

        assert sent_messages[1]["role"] == "user"
        assert "<untrusted_chat_history>" in sent_messages[1]["content"]

        assert sent_messages[2]["role"] == "assistant"
        assert sent_messages[2]["content"] == "方案如下：1.方案A 2.方案B"
        assert "<untrusted_chat_history>" not in sent_messages[2]["content"]

        assert sent_messages[3]["role"] == "user"
        assert "Current system time:" in sent_messages[3]["content"]

        assert sent_messages[4]["role"] == "user"
        assert "第二点具体展开讲讲" in sent_messages[4]["content"]


@pytest.mark.asyncio
async def test_agent_strips_mimicked_prefix():
    """测试防御性清理：即使模型模仿历史前缀输出了时间戳与昵称，也会被安全剔除"""
    session_factory = FakeSessionFactory(AsyncMock())

    choice_mock = MagicMock()
    choice_mock.message.tool_calls = None
    choice_mock.message.content = "[2026-09-18 10:05:00] Chimey (本助手): 这是干净的回答正文。"
    choice_mock.message.to_dict.return_value = {
        "role": "assistant",
        "content": choice_mock.message.content,
    }
    fake_response = MagicMock(choices=[choice_mock])

    with patch("src.services.agent.llm_complete", new=AsyncMock(return_value=fake_response)):
        agent = AgentService()
        reply = await agent.chat(
            session_factory=session_factory,
            chat_id=123,
            chat_title="Test Chat",
            timezone_str="Asia/Shanghai",
            user_query="你好",
            recent_context=[],
            llm_config=_llm_cfg(),
        )

        assert reply == "这是干净的回答正文。"


@pytest.mark.asyncio
async def test_agent_reasoning_effort_configurable():
    """测试思考等级 (reasoning_effort) 可配置化并正确透传给 litellm.acompletion"""
    session_factory = FakeSessionFactory(AsyncMock())

    choice_mock = MagicMock()
    choice_mock.message.tool_calls = None
    choice_mock.message.content = "思考完成后的结论。"
    choice_mock.message.to_dict.return_value = {
        "role": "assistant",
        "content": "思考完成后的结论。",
    }
    fake_response = MagicMock(choices=[choice_mock])

    # 1. 配置 reasoning_effort="high"
    with patch("src.services.agent.llm_complete", new=AsyncMock(return_value=fake_response)) as mock_litellm:
        agent = AgentService()
        await agent.chat(
            session_factory=session_factory,
            chat_id=123,
            chat_title="Test Chat",
            timezone_str="Asia/Shanghai",
            user_query="复杂逻辑推理",
            recent_context=[],
            llm_config=_llm_cfg(reasoning_effort="high"),
        )
        assert mock_litellm.call_count == 1
        assert mock_litellm.call_args.args[0].reasoning_effort == "high"

    # 2. 默认 None 时不污染额外参数
    with patch("src.services.agent.llm_complete", new=AsyncMock(return_value=fake_response)) as mock_litellm:
        agent = AgentService()
        await agent.chat(
            session_factory=session_factory,
            chat_id=123,
            chat_title="Test Chat",
            timezone_str="Asia/Shanghai",
            user_query="常规问答",
            recent_context=[],
            llm_config=_llm_cfg(reasoning_effort=None),
        )
        assert mock_litellm.call_count == 1
        assert mock_litellm.call_args.args[0].reasoning_effort is None


@pytest.mark.asyncio
async def test_agent_tool_and_llm_timing_logging(caplog):
    import logging

    session_factory = FakeSessionFactory(AsyncMock())

    tool_call_mock = MagicMock()
    tool_call_mock.id = "call_xyz"
    tool_call_mock.function.name = "search_chat_history"
    tool_call_mock.function.arguments = (
        '{"start_time": "2026-09-17T00:00:00+08:00", "end_time": "2026-09-17T23:59:59+08:00"}'
    )

    choice1 = MagicMock()
    choice1.message.tool_calls = [tool_call_mock]
    choice1.message.to_dict.return_value = {
        "role": "assistant",
        "tool_calls": [{"id": "call_xyz", "function": {"name": "search_chat_history"}}],
    }
    response1 = MagicMock(choices=[choice1])

    choice2 = MagicMock()
    choice2.message.tool_calls = None
    choice2.message.content = "查询结果展示完毕。"
    choice2.message.to_dict.return_value = {"role": "assistant", "content": choice2.message.content}
    response2 = MagicMock(choices=[choice2])

    with caplog.at_level(logging.INFO, logger="chimey.agent"):
        with patch("src.services.agent.llm_complete", new=AsyncMock(side_effect=[response1, response2])):
            with patch(
                "src.services.agent.dispatch_tool_call",
                new=AsyncMock(return_value=[{"speaker": "Bob", "text": "Hello"}]),
            ):
                agent = AgentService()
                await agent.chat(
                    session_factory=session_factory,
                    chat_id=456,
                    chat_title="Timing Chat",
                    timezone_str="Asia/Shanghai",
                    user_query="查记录",
                    recent_context=[],
                    llm_config=_llm_cfg(),
                )

    log_text = caplog.text
    # 校验工具执行时间日志
    assert "🛠️ [Tool Executed] Chat: 456 | Tool: search_chat_history | Time:" in log_text
    # 校验 Agent 完成时的整体时间与 LLM / 工具时间细分
    assert "🎯 [Agent Completed]" in log_text
    assert "LLM:" in log_text
    assert "Tools:" in log_text


def _make_text_response(content, finish_reason="stop"):
    """构造无工具调用的文本回复 mock"""
    choice = MagicMock()
    choice.message.tool_calls = None
    choice.message.content = content
    choice.finish_reason = finish_reason
    choice.message.to_dict.return_value = {"role": "assistant", "content": content}
    resp = MagicMock(choices=[choice])
    resp.usage = None
    return resp


@pytest.mark.asyncio
async def test_agent_empty_content_returns_honest_message():
    """循环内空 content：不区分原因，直接坦诚告知无法回答，不做循环内追问"""
    session_factory = FakeSessionFactory(AsyncMock())
    fake_response = _make_text_response("", finish_reason="content_filter")

    with patch("src.services.agent.llm_complete", new=AsyncMock(return_value=fake_response)) as mock_litellm:
        agent = AgentService()
        reply = await agent.chat(
            session_factory=session_factory,
            chat_id=123,
            chat_title="Test Chat",
            timezone_str="Asia/Shanghai",
            user_query="讲个恐怖故事",
            recent_context=[],
            llm_config=_llm_cfg(),
        )

        assert "无法回答" in reply
        assert "已收到您的消息" not in reply
        # 循环内不做兜底追问，只调用一次
        assert mock_litellm.call_count == 1


@pytest.mark.asyncio
async def test_agent_max_rounds_final_summary_appends_nudge():
    """达到最大步数后的兜底总结：追加显式提示词；保留 tools 参数保缓存，tool_choice=none 禁止再调工具"""
    session_factory = FakeSessionFactory(AsyncMock())

    tool_call_mock = MagicMock()
    tool_call_mock.id = "call_xyz"
    tool_call_mock.function.name = "search_chat_history"
    tool_call_mock.function.arguments = "{}"
    choice1 = MagicMock()
    choice1.message.tool_calls = [tool_call_mock]
    choice1.message.to_dict.return_value = {"role": "assistant", "tool_calls": []}
    response1 = MagicMock(choices=[choice1])

    final_choice = MagicMock()
    final_choice.message.tool_calls = None
    final_choice.message.content = "根据已有结果总结如下。"
    final_choice.message.to_dict.return_value = {"role": "assistant", "content": "x"}
    final_response = MagicMock(choices=[final_choice])
    final_response.usage = None

    with patch(
        "src.services.agent.llm_complete", new=AsyncMock(side_effect=[response1, final_response])
    ) as mock_litellm:
        with patch(
            "src.services.agent.dispatch_tool_call",
            new=AsyncMock(return_value=[{"speaker": "Bob", "text": "hi"}]),
        ):
            agent = AgentService(max_iterations=1)
            reply = await agent.chat(
                session_factory=session_factory,
                chat_id=123,
                chat_title="Test Chat",
                timezone_str="Asia/Shanghai",
                user_query="查记录",
                recent_context=[],
                llm_config=_llm_cfg(),
            )

            assert reply == "根据已有结果总结如下。"
            assert mock_litellm.call_count == 2
            final_req = mock_litellm.call_args_list[1].args[0]
            # final 调用参数与循环内一字不差（tools + tool_choice="auto"），保 prompt 前缀缓存；
            # 禁止再调工具靠追加的 user 尾指令约束（尾部 system 会被 Claude/Gemini 抽到顶层 system、丢失位置）
            assert final_req.tools is not None
            assert final_req.tool_choice == "auto"
            last_msg = final_req.messages[-1]
            assert last_msg["role"] == "user"
            assert "Maximum tool-calling steps reached" in last_msg["content"]


def _make_usage(prompt=1000, completion=50, cached=800):
    usage = MagicMock()
    usage.prompt_tokens = prompt
    usage.completion_tokens = completion
    details = MagicMock()
    details.cached_tokens = cached
    usage.prompt_tokens_details = details
    return usage


def test_get_cached_tokens():
    from src.services.agent_types import get_cached_tokens

    # 标准位置有值
    assert get_cached_tokens(MagicMock(usage=_make_usage(cached=800))) == 800
    # 无 details
    assert get_cached_tokens(MagicMock(usage=MagicMock(prompt_tokens_details=None))) == 0
    # 无 usage
    assert get_cached_tokens(MagicMock(usage=None)) == 0
    # cached 为 None
    assert get_cached_tokens(MagicMock(usage=_make_usage(cached=None))) == 0


@pytest.mark.asyncio
async def test_agent_logs_cached_tokens_per_call(caplog):
    """每次 LLM 调用的缓存命中数打进日志；汇总行含 cached 总数"""
    import logging

    session_factory = FakeSessionFactory(AsyncMock())
    resp = _make_text_response("你好呀。", finish_reason="stop")
    resp.usage = _make_usage(prompt=1000, completion=50, cached=800)

    with patch("src.services.agent.llm_complete", new=AsyncMock(return_value=resp)):
        agent = AgentService()
        with caplog.at_level(logging.INFO, logger="chimey.agent"):
            reply = await agent.chat(
                session_factory=session_factory,
                chat_id=123,
                chat_title="Test Chat",
                timezone_str="Asia/Shanghai",
                user_query="你好呀",
                recent_context=[],
                llm_config=_llm_cfg(),
            )

    assert reply == "你好呀。"
    assert "prompt=1000 (cached=800) completion=50" in caplog.text
    assert "cached=800" in caplog.text


@pytest.mark.asyncio
async def test_agent_direct_multimodal_image():
    session_factory = FakeSessionFactory(AsyncMock())
    resp = _make_text_response("我看到了一只猫。")

    with patch("src.services.agent.llm_complete", new=AsyncMock(return_value=resp)) as mock_call:
        agent = AgentService()
        reply = await agent.chat(
            session_factory=session_factory,
            chat_id=123,
            chat_title="Test Chat",
            timezone_str="Asia/Shanghai",
            user_query="图里有什么？",
            recent_context=[],
            llm_config=_llm_cfg(model="gpt-6-luna", supports_vision=True),
            image_data_url="data:image/jpeg;base64,cat123",
        )
        assert reply == "我看到了一只猫。"
        sent_messages = mock_call.call_args.args[0].messages
        user_msg = [m for m in sent_messages if m.get("role") == "user"][-1]
        assert isinstance(user_msg["content"], list)
        assert user_msg["content"][0]["type"] == "text"
        assert user_msg["content"][1]["type"] == "image_url"
        assert user_msg["content"][1]["image_url"]["url"] == "data:image/jpeg;base64,cat123"


@pytest.mark.asyncio
async def test_agent_vision_adapter_image():
    session_factory = FakeSessionFactory(AsyncMock())
    resp = _make_text_response("根据图片分析，报错原因是端口冲突。")

    vision_usage = LLMCallUsage(
        provider_name="SiliconFlow",
        model_key="Qwen/Qwen2.5-VL-72B",
        prompt_tokens=100,
        cached_tokens=0,
        completion_tokens=20,
        credits_cost=0.5,
    )
    mock_describe = AsyncMock(
        return_value=VisionResult(
            content_block="<image_content>【OCR】：Port 8080 already in use</image_content>",
            usage=vision_usage,
        )
    )

    vision_cfg = ResolvedVisionConfig(
        mode="adapter",
        model="Qwen/Qwen2.5-VL-72B",
        api_base="https://api.siliconflow.cn/v1",
        api_key="sk-vision",
    )
    with (
        patch("src.services.agent.vision_service.describe_image", mock_describe),
        patch("src.services.agent.llm_complete", new=AsyncMock(return_value=resp)) as mock_call,
    ):
        agent = AgentService()
        reply = await agent.chat(
            session_factory=session_factory,
            chat_id=123,
            chat_title="Test Chat",
            timezone_str="Asia/Shanghai",
            user_query="为什么启动失败？",
            recent_context=[],
            llm_config=_llm_cfg(model="openai/deepseek-chat", vision=vision_cfg),
            image_data_url="data:image/jpeg;base64,err456",
        )
        assert reply == "根据图片分析，报错原因是端口冲突。"
        mock_describe.assert_awaited_once()
        assert len(reply.usage_records) == 1
        assert reply.usage_records[0] == vision_usage
        sent_messages = mock_call.call_args.args[0].messages
        user_msg = [m for m in sent_messages if m.get("role") == "user"][-1]
        assert isinstance(user_msg["content"], str)
        assert "<image_content>" in user_msg["content"]
        assert "Port 8080 already in use" in user_msg["content"]


@pytest.mark.asyncio
async def test_agent_attaches_partial_usage_to_exception_without_mutable_state():
    """多轮 ReAct 中途失败时，AgentService 不再写入共享 last_response，而将已产生流水挂到异常上"""
    session_factory = FakeSessionFactory(AsyncMock())

    tool_call = MagicMock()
    tool_call.id = "call_1"
    tool_call.function.name = "search_chat_history"
    tool_call.function.arguments = '{"query": "hi"}'

    choice1 = MagicMock()
    choice1.message.tool_calls = [tool_call]
    choice1.message.to_dict.return_value = {"role": "assistant", "tool_calls": []}

    resp1 = MagicMock(
        choices=[choice1],
        usage=MagicMock(
            prompt_tokens=120,
            completion_tokens=30,
            prompt_tokens_details=MagicMock(cached_tokens=0),
        ),
    )

    agent = AgentService()
    assert not hasattr(agent, "last_response")

    with (
        patch("src.services.agent.llm_complete", new=AsyncMock(side_effect=[resp1, RuntimeError("round2 down")])),
        patch("src.services.agent.dispatch_tool_call", new=AsyncMock(return_value={"messages": []})),
    ):
        with pytest.raises(RuntimeError, match="round2 down") as exc_info:
            await agent.chat(
                session_factory=session_factory,
                chat_id=123,
                chat_title="Test Chat",
                timezone_str="Asia/Shanghai",
                user_query="查历史",
                recent_context=[],
                llm_config=_llm_cfg(model="openai/deepseek-chat"),
            )

    assert not hasattr(agent, "last_response")
    partial = getattr(exc_info.value, "partial_usage_records", None)
    assert partial is not None and len(partial) == 1
    assert partial[0].prompt_tokens == 120
    assert partial[0].completion_tokens == 30


@pytest.mark.asyncio
async def test_agent_concurrent_vision_adapter_usage_isolated():
    """共享同一 AgentService 与 VisionService 并发看图时，各请求用量相互隔离不串账。"""
    import asyncio

    from src.services.billing import ModelPricing

    session_factory = FakeSessionFactory(AsyncMock())
    agent = AgentService()

    async def fake_acompletion(req):
        model = req.model
        await asyncio.sleep(0.01)
        if model == "vision-a":
            resp = MagicMock(choices=[MagicMock(message=MagicMock(content="图A描述"))])
            resp.usage = _make_usage(prompt=100, completion=10, cached=0)
            return resp
        if model == "vision-b":
            resp = MagicMock(choices=[MagicMock(message=MagicMock(content="图B描述"))])
            resp.usage = _make_usage(prompt=500, completion=50, cached=0)
            return resp
        if model == "model-a":
            resp = _make_text_response("回答A")
            resp.usage = _make_usage(prompt=200, completion=20, cached=0)
            return resp
        resp = _make_text_response("回答B")
        resp.usage = _make_usage(prompt=800, completion=80, cached=0)
        return resp

    cfg_a = _llm_cfg(
        model="model-a",
        pricing=ModelPricing("ProvA", "model-a", input_price_per_m=1000.0, output_price_per_m=1000.0),
        vision=ResolvedVisionConfig(
            mode="adapter",
            model="vision-a",
            api_key="sk-va",
            pricing=ModelPricing("VisA", "vision-a", input_price_per_m=1000.0, output_price_per_m=1000.0),
        ),
    )
    cfg_b = _llm_cfg(
        model="model-b",
        pricing=ModelPricing("ProvB", "model-b", input_price_per_m=1000.0, output_price_per_m=1000.0),
        vision=ResolvedVisionConfig(
            mode="adapter",
            model="vision-b",
            api_key="sk-vb",
            pricing=ModelPricing("VisB", "vision-b", input_price_per_m=1000.0, output_price_per_m=1000.0),
        ),
    )

    with (
        patch("src.services.agent.llm_complete", side_effect=fake_acompletion),
        patch("src.services.vision.llm_complete", side_effect=fake_acompletion),
    ):
        res_a, res_b = await asyncio.gather(
            agent.chat(
                session_factory=session_factory,
                chat_id=1,
                chat_title="Group A",
                timezone_str="Asia/Shanghai",
                user_query="看图A",
                recent_context=[],
                llm_config=cfg_a,
                image_data_url="data:image/jpeg;base64,a",
            ),
            agent.chat(
                session_factory=session_factory,
                chat_id=2,
                chat_title="Group B",
                timezone_str="Asia/Shanghai",
                user_query="看图B",
                recent_context=[],
                llm_config=cfg_b,
                image_data_url="data:image/jpeg;base64,b",
            ),
        )

    assert res_a == "回答A"
    assert res_b == "回答B"
    assert [r.model_key for r in res_a.usage_records] == ["vision-a", "model-a"]
    assert res_a.prompt_tokens == 300 and res_a.completion_tokens == 30
    assert [r.model_key for r in res_b.usage_records] == ["vision-b", "model-b"]
    assert res_b.prompt_tokens == 1300 and res_b.completion_tokens == 130


@pytest.mark.asyncio
async def test_agent_vision_adapter_partial_usage_preserved_on_main_llm_failure():
    """视觉调用成功但主模型报错时，已产生的视觉模型用量仍挂到异常 partial_usage_records。"""
    from src.services.billing import ModelPricing

    session_factory = FakeSessionFactory(AsyncMock())
    agent = AgentService()
    v_resp = MagicMock(choices=[MagicMock(message=MagicMock(content="OCR 结果"))])
    v_resp.usage = _make_usage(prompt=300, completion=40, cached=0)

    cfg = _llm_cfg(
        vision=ResolvedVisionConfig(
            mode="adapter",
            model="openai/vl-model",
            api_key="sk-v",
            pricing=ModelPricing("Vis", "vl-model", input_price_per_m=1000.0, output_price_per_m=2000.0),
        )
    )
    with (
        patch("src.services.vision.llm_complete", new=AsyncMock(return_value=v_resp)),
        patch("src.services.agent.llm_complete", new=AsyncMock(side_effect=RuntimeError("main down"))),
    ):
        with pytest.raises(RuntimeError, match="main down") as exc_info:
            await agent.chat(
                session_factory=session_factory,
                chat_id=123,
                chat_title="Test",
                timezone_str="Asia/Shanghai",
                user_query="看图",
                recent_context=[],
                llm_config=cfg,
                image_data_url="data:image/jpeg;base64,img",
            )

    partial = getattr(exc_info.value, "partial_usage_records", None)
    assert partial is not None and len(partial) == 1
    assert partial[0].model_key == "vl-model"
    assert partial[0].prompt_tokens == 300

