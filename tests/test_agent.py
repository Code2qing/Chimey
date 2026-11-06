from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.agent import AgentService


@pytest.mark.asyncio
async def test_agent_early_exit_without_tools():
    mock_session = AsyncMock()

    # 模拟 LiteLLM 一次性直接返回文本回复，不触发工具调用
    choice_mock = MagicMock()
    choice_mock.message.tool_calls = None
    choice_mock.message.content = "今天天气很好。"
    choice_mock.message.to_dict.return_value = {"role": "assistant", "content": "今天天气很好。"}

    fake_response = MagicMock(choices=[choice_mock])

    with patch("litellm.acompletion", new=AsyncMock(return_value=fake_response)) as mock_litellm:
        agent = AgentService()
        reply = await agent.chat(
            session=mock_session,
            chat_id=123,
            chat_title="Test Chat",
            timezone_str="Asia/Shanghai",
            user_query="你好呀",
            recent_context=[],
            bot_name="MyCustomBot",
        )

        assert reply == "今天天气很好。"
        assert mock_litellm.call_count == 1

        # 检查传入 system prompt 是否包含时空注入与安全防护规则
        sent_messages = mock_litellm.call_args.kwargs["messages"]
        system_content = sent_messages[0]["content"]
        assert "专属智能记忆智能体【MyCustomBot】" in system_content
        assert "当前现实系统时间" in system_content
        assert "Asia/Shanghai" in system_content
        assert "Test Chat" in system_content
        assert "严禁系统架构渗透与工程信息刺探" in system_content


@pytest.mark.asyncio
async def test_agent_sender_identity_prefix():
    """测试当前提问消息是否正确拼接了时间戳、发送人姓名、用户名与不可变 User ID"""
    mock_session = AsyncMock()

    choice_mock = MagicMock()
    choice_mock.message.tool_calls = None
    choice_mock.message.content = "张三你好！"
    choice_mock.message.to_dict.return_value = {"role": "assistant", "content": "张三你好！"}
    fake_response = MagicMock(choices=[choice_mock])

    with patch("litellm.acompletion", new=AsyncMock(return_value=fake_response)) as mock_litellm:
        agent = AgentService()
        await agent.chat(
            session=mock_session,
            chat_id=123,
            chat_title="Test Chat",
            timezone_str="Asia/Shanghai",
            user_query="我昨天说了什么？",
            recent_context=[],
            sender_name="张三",
        )

        sent_messages = mock_litellm.call_args.kwargs["messages"]
        user_msg = [m for m in sent_messages if m.get("role") == "user"][0]
        # 验证发送给大模型的 user 消息内容带有与历史工作记忆严格对齐的格式：[时间] 发言人: 内容
        assert "张三: 我昨天说了什么？" in user_msg["content"]
        assert user_msg["content"].startswith("[")


@pytest.mark.asyncio
async def test_agent_message_id_and_reply_pointer():
    """测试提问消息注入 [message_id: ...] 与 [reply_to: ...] 指针"""
    mock_session = AsyncMock()

    choice_mock = MagicMock()
    choice_mock.message.tool_calls = None
    choice_mock.message.content = "这家店非常正宗！"
    choice_mock.message.to_dict.return_value = {"role": "assistant", "content": "这家店非常正宗！"}
    fake_response = MagicMock(choices=[choice_mock])

    with patch("litellm.acompletion", new=AsyncMock(return_value=fake_response)) as mock_litellm:
        agent = AgentService()
        await agent.chat(
            session=mock_session,
            chat_id=123,
            chat_title="Test Chat",
            timezone_str="Asia/Shanghai",
            user_query="这家店怎么样？",
            recent_context=[],
            sender_name="Dave",
            current_message_id=9099,
            target_reply_info={
                "message_id": 9050,
                "speaker": "Bob",
                "quote_text": "日料店",
            },
        )

        sent_messages = mock_litellm.call_args.kwargs["messages"]
        user_msg = [m for m in sent_messages if m.get("role") == "user"][0]
        content = user_msg["content"]

        # 验证消息头包含 message_id 与 reply_to (含 quote)
        assert "[message_id: 9099]" in content
        assert 'Dave: [reply_to: 9050 (Bob): "日料店"] 这家店怎么样？' in content


@pytest.mark.asyncio
async def test_agent_react_tool_calling_loop():
    mock_session = AsyncMock()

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
        "litellm.acompletion", new=AsyncMock(side_effect=[response1, response2])
    ) as mock_litellm:
        with patch(
            "src.services.agent.dispatch_tool_call",
            new=AsyncMock(return_value=[{"speaker": "张三", "text": "PostgreSQL 向量库不错"}]),
        ) as mock_dispatch:
            agent = AgentService()
            reply = await agent.chat(
                session=mock_session,
                chat_id=123,
                chat_title="Test Chat",
                timezone_str="Asia/Shanghai",
                user_query="昨天张三说了什么？",
                recent_context=[],
            )

            assert reply == "昨天张三讨论了关于 PostgreSQL 向量库的选型。"
            assert mock_litellm.call_count == 2
            mock_dispatch.assert_called_once()

            # 验证工具返回的结果是否被 <untrusted_chat_history> 安全沙箱包裹
            call2_messages = mock_litellm.call_args_list[1].kwargs["messages"]
            tool_msg = [m for m in call2_messages if m.get("role") == "tool"][0]
            assert "<untrusted_chat_history>" in tool_msg["content"]
            assert "</untrusted_chat_history>" in tool_msg["content"]


@pytest.mark.asyncio
async def test_agent_tool_error_resilience():
    """容灾测试：当工具执行中途抛出异常时，Agent 沙箱捕获错误并不崩溃，允许模型继续总结回复"""
    mock_session = AsyncMock()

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

    with patch("litellm.acompletion", new=AsyncMock(side_effect=[response1, response2])):
        # 模拟工具执行抛出未捕获的严重异常
        with patch(
            "src.services.agent.dispatch_tool_call",
            side_effect=Exception("Database connection timeout"),
        ):
            agent = AgentService()
            reply = await agent.chat(
                session=mock_session,
                chat_id=123,
                chat_title="Test Chat",
                timezone_str="Asia/Shanghai",
                user_query="帮我查下记忆",
                recent_context=[],
            )
            # 对话没有被中断，成功返回模型降级后的回复
            assert reply == "抱歉，检索暂时出现波动，但群里讨论很少。"


@pytest.mark.asyncio
async def test_agent_assistant_role_in_context():
    """测试当上下文包含机器人自身历史消息 (role=assistant) 时，原生保留且不包裹 untrusted 标签"""
    mock_session = AsyncMock()

    choice_mock = MagicMock()
    choice_mock.message.tool_calls = None
    choice_mock.message.content = "第二点是指..."
    choice_mock.message.to_dict.return_value = {"role": "assistant", "content": "第二点是指..."}
    fake_response = MagicMock(choices=[choice_mock])

    recent_context = [
        {"role": "user", "content": "[2026-09-18 10:00:00] Alice: 请列出方案"},
        {"role": "assistant", "content": "方案如下：1.方案A 2.方案B"},
    ]

    with patch("litellm.acompletion", new=AsyncMock(return_value=fake_response)) as mock_litellm:
        agent = AgentService()
        reply = await agent.chat(
            session=mock_session,
            chat_id=123,
            chat_title="Test Chat",
            timezone_str="Asia/Shanghai",
            user_query="第二点具体展开讲讲",
            recent_context=recent_context,
            sender_name="Alice",
        )

        assert reply == "第二点是指..."
        sent_messages = mock_litellm.call_args.kwargs["messages"]

        # 检查上下文：第 0 个是 system，第 1 个是 user (带 untrusted)，第 2 个是 assistant (不带 untrusted)，第 3 个是当前 user query
        assert sent_messages[0]["role"] == "system"

        assert sent_messages[1]["role"] == "user"
        assert "<untrusted_chat_history>" in sent_messages[1]["content"]

        assert sent_messages[2]["role"] == "assistant"
        assert sent_messages[2]["content"] == "方案如下：1.方案A 2.方案B"
        assert "<untrusted_chat_history>" not in sent_messages[2]["content"]

        assert sent_messages[3]["role"] == "user"
        assert "第二点具体展开讲讲" in sent_messages[3]["content"]


@pytest.mark.asyncio
async def test_agent_strips_mimicked_prefix():
    """测试防御性清理：即使模型模仿历史前缀输出了时间戳与昵称，也会被安全剔除"""
    mock_session = AsyncMock()

    choice_mock = MagicMock()
    choice_mock.message.tool_calls = None
    choice_mock.message.content = "[2026-09-18 10:05:00] Memoflow (本助手): 这是干净的回答正文。"
    choice_mock.message.to_dict.return_value = {
        "role": "assistant",
        "content": choice_mock.message.content,
    }
    fake_response = MagicMock(choices=[choice_mock])

    with patch("litellm.acompletion", new=AsyncMock(return_value=fake_response)):
        agent = AgentService()
        reply = await agent.chat(
            session=mock_session,
            chat_id=123,
            chat_title="Test Chat",
            timezone_str="Asia/Shanghai",
            user_query="你好",
            recent_context=[],
        )

        assert reply == "这是干净的回答正文。"


@pytest.mark.asyncio
async def test_agent_reasoning_effort_configurable():
    """测试思考等级 (reasoning_effort) 可配置化并正确透传给 litellm.acompletion"""
    mock_session = AsyncMock()

    choice_mock = MagicMock()
    choice_mock.message.tool_calls = None
    choice_mock.message.content = "思考完成后的结论。"
    choice_mock.message.to_dict.return_value = {
        "role": "assistant",
        "content": "思考完成后的结论。",
    }
    fake_response = MagicMock(choices=[choice_mock])

    # 1. 配置 reasoning_effort="high"
    with patch("litellm.acompletion", new=AsyncMock(return_value=fake_response)) as mock_litellm:
        agent = AgentService(reasoning_effort="high")
        await agent.chat(
            session=mock_session,
            chat_id=123,
            chat_title="Test Chat",
            timezone_str="Asia/Shanghai",
            user_query="复杂逻辑推理",
            recent_context=[],
        )
        assert mock_litellm.call_count == 1
        assert mock_litellm.call_args.kwargs.get("reasoning_effort") == "high"

    # 2. 默认 None 时不污染额外参数
    with patch("litellm.acompletion", new=AsyncMock(return_value=fake_response)) as mock_litellm:
        agent = AgentService(reasoning_effort=None)
        await agent.chat(
            session=mock_session,
            chat_id=123,
            chat_title="Test Chat",
            timezone_str="Asia/Shanghai",
            user_query="常规问答",
            recent_context=[],
        )
        assert mock_litellm.call_count == 1
        assert "reasoning_effort" not in mock_litellm.call_args.kwargs


@pytest.mark.asyncio
async def test_agent_tool_and_llm_timing_logging(caplog):
    import logging

    mock_session = AsyncMock()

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

    with caplog.at_level(logging.INFO, logger="memoflow.agent"):
        with patch("litellm.acompletion", new=AsyncMock(side_effect=[response1, response2])):
            with patch(
                "src.services.agent.dispatch_tool_call",
                new=AsyncMock(return_value=[{"speaker": "Bob", "text": "Hello"}]),
            ):
                agent = AgentService()
                await agent.chat(
                    session=mock_session,
                    chat_id=456,
                    chat_title="Timing Chat",
                    timezone_str="Asia/Shanghai",
                    user_query="查记录",
                    recent_context=[],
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
    mock_session = AsyncMock()
    fake_response = _make_text_response("", finish_reason="content_filter")

    with patch("litellm.acompletion", new=AsyncMock(return_value=fake_response)) as mock_litellm:
        agent = AgentService()
        reply = await agent.chat(
            session=mock_session,
            chat_id=123,
            chat_title="Test Chat",
            timezone_str="Asia/Shanghai",
            user_query="讲个恐怖故事",
            recent_context=[],
        )

        assert "无法回答" in reply
        assert "已收到您的消息" not in reply
        # 循环内不做兜底追问，只调用一次
        assert mock_litellm.call_count == 1


@pytest.mark.asyncio
async def test_agent_max_rounds_final_summary_appends_nudge():
    """达到最大步数后的兜底总结：追加显式提示词；保留 tools 参数保缓存，tool_choice=none 禁止再调工具"""
    mock_session = AsyncMock()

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
        "litellm.acompletion", new=AsyncMock(side_effect=[response1, final_response])
    ) as mock_litellm:
        with patch(
            "src.services.agent.dispatch_tool_call",
            new=AsyncMock(return_value=[{"speaker": "Bob", "text": "hi"}]),
        ):
            agent = AgentService(max_iterations=1)
            reply = await agent.chat(
                session=mock_session,
                chat_id=123,
                chat_title="Test Chat",
                timezone_str="Asia/Shanghai",
                user_query="查记录",
                recent_context=[],
            )

            assert reply == "根据已有结果总结如下。"
            assert mock_litellm.call_count == 2
            final_kwargs = mock_litellm.call_args_list[1].kwargs
            # final 调用参数与循环内一字不差（tools + tool_choice="auto"），保 prompt 前缀缓存；
            # 禁止再调工具靠追加的 user 尾指令约束（尾部 system 会被 Claude/Gemini 抽到顶层 system、丢失位置）
            assert "tools" in final_kwargs
            assert final_kwargs["tool_choice"] == "auto"
            last_msg = final_kwargs["messages"][-1]
            assert last_msg["role"] == "user"
            assert "已达到最大查询步数" in last_msg["content"]


def _make_usage(prompt=1000, completion=50, cached=800):
    usage = MagicMock()
    usage.prompt_tokens = prompt
    usage.completion_tokens = completion
    details = MagicMock()
    details.cached_tokens = cached
    usage.prompt_tokens_details = details
    return usage


def test_get_cached_tokens():
    from src.services.agent import _get_cached_tokens

    # 标准位置有值
    assert _get_cached_tokens(MagicMock(usage=_make_usage(cached=800))) == 800
    # 无 details
    assert _get_cached_tokens(MagicMock(usage=MagicMock(prompt_tokens_details=None))) == 0
    # 无 usage
    assert _get_cached_tokens(MagicMock(usage=None)) == 0
    # cached 为 None
    assert _get_cached_tokens(MagicMock(usage=_make_usage(cached=None))) == 0


@pytest.mark.asyncio
async def test_agent_logs_cached_tokens_per_call(caplog):
    """每次 LLM 调用的缓存命中数打进日志；汇总行含 cached 总数"""
    import logging

    mock_session = AsyncMock()
    resp = _make_text_response("你好呀。", finish_reason="stop")
    resp.usage = _make_usage(prompt=1000, completion=50, cached=800)

    with patch("litellm.acompletion", new=AsyncMock(return_value=resp)):
        agent = AgentService()
        with caplog.at_level(logging.INFO, logger="memoflow.agent"):
            reply = await agent.chat(
                session=mock_session,
                chat_id=123,
                chat_title="Test Chat",
                timezone_str="Asia/Shanghai",
                user_query="你好呀",
                recent_context=[],
            )

    assert reply == "你好呀。"
    assert "prompt=1000 (cached=800) completion=50" in caplog.text
    assert "cached=800" in caplog.text


@pytest.mark.asyncio
async def test_agent_direct_multimodal_image():
    mock_session = AsyncMock()
    resp = _make_text_response("我看到了一只猫。")

    with patch("litellm.acompletion", new=AsyncMock(return_value=resp)) as mock_call:
        agent = AgentService(model="gpt-6-luna", supports_vision=True)
        reply = await agent.chat(
            session=mock_session,
            chat_id=123,
            chat_title="Test Chat",
            timezone_str="Asia/Shanghai",
            user_query="图里有什么？",
            recent_context=[],
            image_data_url="data:image/jpeg;base64,cat123",
        )
        assert reply == "我看到了一只猫。"
        sent_messages = mock_call.call_args.kwargs["messages"]
        user_msg = [m for m in sent_messages if m.get("role") == "user"][0]
        assert isinstance(user_msg["content"], list)
        assert user_msg["content"][0]["type"] == "text"
        assert user_msg["content"][1]["type"] == "image_url"
        assert user_msg["content"][1]["image_url"]["url"] == "data:image/jpeg;base64,cat123"


@pytest.mark.asyncio
async def test_agent_vision_adapter_image():
    mock_session = AsyncMock()
    resp = _make_text_response("根据图片分析，报错原因是端口冲突。")

    mock_vision = AsyncMock()
    mock_vision.describe_image.return_value = "<image_content>【OCR】：Port 8080 already in use</image_content>"

    with (
        patch("src.services.agent.resolve_effective_vision_mode", return_value="adapter"),
        patch("litellm.acompletion", new=AsyncMock(return_value=resp)) as mock_call,
    ):
        agent = AgentService(model="openai/deepseek-chat", vision_service=mock_vision)
        reply = await agent.chat(
            session=mock_session,
            chat_id=123,
            chat_title="Test Chat",
            timezone_str="Asia/Shanghai",
            user_query="为什么启动失败？",
            recent_context=[],
            image_data_url="data:image/jpeg;base64,err456",
        )
        assert reply == "根据图片分析，报错原因是端口冲突。"
        mock_vision.describe_image.assert_called_once()
        sent_messages = mock_call.call_args.kwargs["messages"]
        user_msg = [m for m in sent_messages if m.get("role") == "user"][0]
        assert isinstance(user_msg["content"], str)
        assert "<image_content>" in user_msg["content"]
        assert "Port 8080 already in use" in user_msg["content"]

