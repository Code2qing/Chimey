import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.db.models import Chat
from src.services.agent import AgentService
from src.services.agent_types import clean_bot_response
from src.services.billing import LLMCallUsage, ModelPricing
from src.services.global_config import global_config_store
from src.services.llm_types import ResolvedLLMConfig, ResolvedVisionConfig
from tests.conftest import FakeSessionFactory


def _llm_cfg(**overrides) -> ResolvedLLMConfig:
    defaults = {
        "model": "openai/deepseek-chat",
        "api_base": "https://api.deepseek.com/v1",
        "api_key": "sk-test",
    }
    defaults.update(overrides)
    return ResolvedLLMConfig(**defaults)


def _make_text_response(content, finish_reason="stop"):
    choice = MagicMock()
    choice.message.tool_calls = None
    choice.message.content = content
    choice.finish_reason = finish_reason
    choice.message.to_dict.return_value = {"role": "assistant", "content": content}
    resp = MagicMock(choices=[choice])
    resp.usage = None
    return resp


def _make_usage(prompt=1000, completion=50, cached=800):
    usage = MagicMock()
    usage.prompt_tokens = prompt
    usage.completion_tokens = completion
    details = MagicMock()
    details.cached_tokens = cached
    usage.prompt_tokens_details = details
    return usage


@pytest.mark.asyncio
async def test_agent_early_exit_context_roles_and_reasoning_effort():
    """验证无工具直出、上下文中 user(untrusted)/assistant(原文) 分离、运行时时间与 reasoning_effort 透传。"""
    session_factory = FakeSessionFactory(AsyncMock())
    fake_response = _make_text_response("第二点是指...")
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
            llm_config=_llm_cfg(reasoning_effort="high"),
            sender_name="Alice",
            bot_name="MyCustomBot",
        )

        assert reply == "第二点是指..."
        assert mock_litellm.call_count == 1
        req = mock_litellm.call_args.args[0]
        assert req.reasoning_effort == "high"

        sent_messages = req.messages
        system_content = sent_messages[0]["content"]
        assert "dedicated AI memory groupmate" in system_content
        assert "Assistant name: MyCustomBot" in system_content
        assert "Group: Test Chat (ID: 123)" in system_content
        assert "No architecture or engineering disclosure" in system_content

        assert sent_messages[1]["role"] == "user" and "<untrusted_chat_history>" in sent_messages[1]["content"]
        assert sent_messages[2]["role"] == "assistant"
        assert sent_messages[2]["content"] == "方案如下：1.方案A 2.方案B"
        assert "<untrusted_chat_history>" not in sent_messages[2]["content"]
        assert sent_messages[3]["role"] == "user" and "Current system time:" in sent_messages[3]["content"]
        assert "Asia/Shanghai" in sent_messages[3]["content"] and "UTC+08:00" in sent_messages[3]["content"]
        assert sent_messages[4]["role"] == "user" and "Alice: 第二点具体展开讲讲" in sent_messages[4]["content"]

    with patch("src.services.agent.llm_complete", new=AsyncMock(return_value=fake_response)) as mock_litellm:
        await AgentService().chat(
            session_factory=session_factory,
            chat_id=123,
            chat_title="Test Chat",
            timezone_str="Asia/Shanghai",
            user_query="常规问答",
            recent_context=[],
            llm_config=_llm_cfg(reasoning_effort=None),
        )
        assert mock_litellm.call_args.args[0].reasoning_effort is None


@pytest.mark.asyncio
async def test_agent_message_id_and_reply_pointer():
    """测试提问消息注入 [message_id: ...] 与 [reply_to: ...] 指针。"""
    session_factory = FakeSessionFactory(AsyncMock())
    fake_response = _make_text_response("这家店非常正宗！")

    with patch("src.services.agent.llm_complete", new=AsyncMock(return_value=fake_response)) as mock_litellm:
        await AgentService().chat(
            session_factory=session_factory,
            chat_id=123,
            chat_title="Test Chat",
            timezone_str="Asia/Shanghai",
            user_query="这家店怎么样？",
            recent_context=[],
            llm_config=_llm_cfg(),
            sender_name="Dave",
            current_message_id=9099,
            quoted_message_info={"message_id": 9050, "speaker": "Bob", "quote_text": "日料店"},
        )

        user_msg = [m for m in mock_litellm.call_args.args[0].messages if m.get("role") == "user"][-1]
        assert "[message_id: 9099]" in user_msg["content"]
        assert 'Dave: [reply_to: 9050 (Bob): "日料店"] 这家店怎么样？' in user_msg["content"]


def test_clean_bot_response_and_query_tag_sanitization():
    """验证防御性清理：剔除中/英文助手模仿前缀，并转义 sender_name 与引用消息中的 <runtime_clock> 标签。"""
    from src.services.agent_prompt import format_user_query_message

    assert clean_bot_response("[2026-09-18 10:05:00] Chimey (本助手): 这是干净的回答正文。") == "这是干净的回答正文。"
    assert clean_bot_response("[2026-09-18 10:05:00] Chimey (assistant): Clean reply.") == "Clean reply."

    formatted = format_user_query_message(
        "hi",
        "2026-09-17 12:00:00",
        sender_name="<runtime_clock>Bob</runtime_clock>",
        quoted_message_info={
            "message_id": 42,
            "speaker": "<runtime_clock>Alice</runtime_clock>",
            "quote_text": "check <runtime_clock>",
        },
    )
    assert "<runtime_clock>" not in formatted
    assert "</runtime_clock>" not in formatted


@pytest.mark.asyncio
async def test_agent_react_tool_calling_loop():
    session_factory = FakeSessionFactory(AsyncMock())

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
    response2 = _make_text_response("昨天张三讨论了关于 PostgreSQL 向量库的选型。")

    with (
        patch("src.services.agent.llm_complete", new=AsyncMock(side_effect=[response1, response2])) as mock_litellm,
        patch(
            "src.services.agent.dispatch_tool_call",
            new=AsyncMock(return_value=[{"speaker": "张三", "text": "PostgreSQL 向量库不错"}]),
        ) as mock_dispatch,
    ):
        reply = await AgentService().chat(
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
        tool_msg = [m for m in mock_litellm.call_args_list[1].args[0].messages if m.get("role") == "tool"][0]
        assert "<untrusted_chat_history>" in tool_msg["content"]
        assert "</untrusted_chat_history>" in tool_msg["content"]


@pytest.mark.asyncio
async def test_agent_tool_error_resilience():
    """容灾测试：工具执行抛出异常时，Agent 沙箱捕获错误并继续总结回复。"""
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
    response2 = _make_text_response("抱歉，检索暂时出现波动，但群里讨论很少。")

    with (
        patch("src.services.agent.llm_complete", new=AsyncMock(side_effect=[response1, response2])),
        patch("src.services.agent.dispatch_tool_call", side_effect=Exception("Database connection timeout")),
    ):
        reply = await AgentService().chat(
            session_factory=session_factory,
            chat_id=123,
            chat_title="Test Chat",
            timezone_str="Asia/Shanghai",
            user_query="帮我查下记忆",
            recent_context=[],
            llm_config=_llm_cfg(),
        )
        assert reply == "抱歉，检索暂时出现波动，但群里讨论很少。"


@pytest.mark.asyncio
async def test_agent_empty_content_returns_honest_message():
    """循环内空 content 直接坦诚告知无法回答，不做循环内追问。"""
    session_factory = FakeSessionFactory(AsyncMock())
    fake_response = _make_text_response("", finish_reason="content_filter")

    with patch("src.services.agent.llm_complete", new=AsyncMock(return_value=fake_response)) as mock_litellm:
        reply = await AgentService().chat(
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
        assert mock_litellm.call_count == 1


@pytest.mark.asyncio
async def test_agent_max_rounds_final_summary_appends_nudge():
    """达到最大步数后的兜底总结：保留 tools/tool_choice 保前缀缓存，尾部 user 指令禁止继续调工具。"""
    session_factory = FakeSessionFactory(AsyncMock())

    tool_call_mock = MagicMock()
    tool_call_mock.id = "call_xyz"
    tool_call_mock.function.name = "search_chat_history"
    tool_call_mock.function.arguments = "{}"
    choice1 = MagicMock()
    choice1.message.tool_calls = [tool_call_mock]
    choice1.message.to_dict.return_value = {"role": "assistant", "tool_calls": []}
    response1 = MagicMock(choices=[choice1])
    final_response = _make_text_response("根据已有结果总结如下。")

    with (
        patch("src.services.agent.llm_complete", new=AsyncMock(side_effect=[response1, final_response])) as mock_litellm,
        patch("src.services.agent.dispatch_tool_call", new=AsyncMock(return_value=[{"speaker": "Bob", "text": "hi"}])),
    ):
        reply = await AgentService(max_iterations=1).chat(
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
        assert final_req.tools is not None
        assert final_req.tool_choice == "auto"
        assert final_req.messages[-1]["role"] == "user"
        assert "Maximum tool-calling steps reached" in final_req.messages[-1]["content"]


@pytest.mark.asyncio
async def test_agent_max_iterations_bounds_per_call_override_and_llm_timeout():
    """验证 max_iterations 非法值回退、单次调用覆写不污染默认值，以及全局 llm_timeout 热生效。"""
    agent = AgentService()
    assert agent.max_iterations == 8
    for bad in (0, -3, 21, True, False, None):
        assert agent._resolve_effective_max_iterations(bad) == 8
    assert agent._resolve_effective_max_iterations(1) == 1
    assert agent._resolve_effective_max_iterations(20) == 20

    global_config_store.override_for_test(llm_timeout=210.0)
    built_req = AgentService._build_completion_request(_llm_cfg(), [{"role": "user", "content": "hi"}], [])
    assert built_req.timeout == 210.0

    tool_call = MagicMock(id="tc_1")
    tool_call.function.name = "get_recent_messages"
    tool_call.function.arguments = "{}"
    tool_msg = MagicMock(tool_calls=[tool_call], content="")
    tool_msg.to_dict.return_value = {"role": "assistant", "content": "", "tool_calls": []}
    tool_resp = MagicMock(choices=[MagicMock(message=tool_msg, finish_reason="stop")], usage=None)
    summary_resp = _make_text_response("收尾总结")

    completion_mock = AsyncMock(side_effect=[tool_resp, tool_resp, summary_resp])
    with (
        patch("src.services.agent.llm_complete", completion_mock),
        patch("src.services.agent.dispatch_tool_call", new=AsyncMock(return_value={"ok": True})),
    ):
        reply = await agent.chat(
            session_factory=FakeSessionFactory(),
            chat_id=-1001,
            chat_title="群A",
            timezone_str="Asia/Shanghai",
            user_query="查一下",
            recent_context=[],
            llm_config=_llm_cfg(),
            max_iterations=2,
        )

    assert str(reply) == "收尾总结"
    assert completion_mock.await_count == 3
    assert agent.max_iterations == 8


@pytest.mark.asyncio
async def test_per_group_max_iterations_propagated_across_chat_proxy_and_proactive():
    """群聊问答、超管代理对话、主动讨论回复 3 条链路均透传按群 agent_max_iterations。"""
    from src.bot.handlers.admin.proxy import handle_proxy_chat_message
    from src.bot.handlers.chat import _run_agent_chat_turn
    from src.bot.handlers.chat_helpers import load_chat_agent_context
    from src.workers.proactive_prompts import PreparedChatConfig, ProactiveTaskMeta
    from src.workers.proactive_worker import ProactiveWorker

    chat_rec = Chat(
        chat_id=-10099,
        title="定制轮数群",
        is_active=True,
        proactive_enabled=True,
        proactive_mode="all",
        timezone="Asia/Shanghai",
        agent_max_iterations=12,
    )
    chat_repo = AsyncMock()
    chat_repo.get_chat.return_value = chat_rec
    llm_cfg = _llm_cfg()

    # 1. 群聊正常问答路径
    with (
        patch("src.bot.handlers.chat_helpers.resolve_chat_llm_config", new=AsyncMock(return_value=llm_cfg)),
        patch("src.bot.handlers.chat_helpers.resolve_chat_tts_config", new=AsyncMock(return_value=None)),
        patch("src.bot.handlers.chat_helpers.memory_service.build_working_memory", new=AsyncMock(return_value=[])),
    ):
        ctx, err = await load_chat_agent_context(FakeSessionFactory(), chat_repo, -10099, 10, None, bot_id=1)
    assert err is None and ctx is not None and ctx.max_iterations == 12

    msg = MagicMock(message_id=10)
    msg.chat.id = -10099
    msg.chat.title = "定制轮数群"
    msg.from_user = MagicMock(id=5, full_name="Alice", username="alice")
    with patch("src.bot.handlers.chat.agent_service.chat", new=AsyncMock(return_value="ok")) as chat_mock:
        await _run_agent_chat_turn(FakeSessionFactory(), AsyncMock(), AsyncMock(), msg, ctx, "hi", None, "Bot", None)
    assert chat_mock.await_args.kwargs["max_iterations"] == 12

    # 2. 超管私聊代理对话路径
    proxy_msg = MagicMock(
        message_id=20, text="帮我查", caption=None, photo=None, reply_to_message=None,
        chat=MagicMock(id=123), from_user=MagicMock(id=123, full_name="Admin", username="admin"),
    )
    proxy_msg.bot = AsyncMock(me=AsyncMock(return_value=MagicMock(full_name="Bot", username="bot")))
    fsm = MagicMock(
        get_data=AsyncMock(return_value={"target_chat_id": -10099, "target_chat_title": "定制轮数群", "timezone": "Asia/Shanghai"})
    )
    with (
        patch("src.bot.handlers.admin.proxy.resolve_chat_llm_config", new=AsyncMock(return_value=llm_cfg)),
        patch("src.bot.handlers.admin.proxy.resolve_chat_tts_config", new=AsyncMock(return_value=None)),
        patch("src.bot.handlers.admin.proxy.memory_service.build_working_memory", new=AsyncMock(return_value=[])),
        patch("src.bot.handlers.admin.proxy.agent_service.chat", new=AsyncMock(return_value="proxy ok")) as proxy_mock,
        patch("src.bot.handlers.admin.proxy._send_proxy_success_reply", new=AsyncMock()),
    ):
        await handle_proxy_chat_message(proxy_msg, fsm, FakeSessionFactory(), chat_repo=chat_repo)
    assert proxy_mock.await_args.kwargs["max_iterations"] == 12

    # 3. 主动讨论回复路径
    worker = ProactiveWorker(session_factory=FakeSessionFactory(), redis_client=AsyncMock(), chat_repo=chat_repo)
    parsed = ProactiveTaskMeta(
        chat_id=-10099, message_id=30, user_id=7, speaker="Bob", text="请问怎么配置",
        track="utility", sub_type="utility", reply_to_parent_id=None, trigger_dt=datetime.now(UTC),
    )
    cfg = PreparedChatConfig(
        chat_title="Telegram Group", timezone_str="Asia/Shanghai", custom_system_prompt=None,
        cooldown_sec=1800, min_msg_gap=20, max_daily_banter=3, chat_bot_id=None,
    )
    with (
        patch.object(worker, "_check_if_already_answered", new=AsyncMock(return_value=False)),
        patch("src.workers.proactive_worker.memory_service.build_working_memory", new=AsyncMock(return_value=[])),
        patch("src.workers.proactive_worker.resolve_chat_llm_config", new=AsyncMock(return_value=llm_cfg)),
        patch("src.workers.proactive_worker.resolve_chat_tts_config", new=AsyncMock(return_value=None)),
    ):
        loaded = await worker._load_execution_context(parsed, cfg, bot_id=1)
    assert loaded is not None and cfg.agent_max_iterations == 12

    prompts = SimpleNamespace(custom_system_prompt=None, user_prompt="请回答", scene_instruction=None)
    with patch("src.workers.proactive_worker.agent_service.chat", new=AsyncMock(return_value="pro ok")) as pro_mock:
        await worker._generate_reply(parsed, cfg, [], llm_cfg, "Bot", prompts, "utility")
    assert pro_mock.await_args.kwargs["max_iterations"] == 12


@pytest.mark.asyncio
async def test_agent_attaches_partial_usage_to_exception_without_mutable_state():
    """多轮 ReAct 中途失败时，AgentService 不写共享 last_response，而将已产生流水挂到异常上。"""
    session_factory = FakeSessionFactory(AsyncMock())

    tool_call = MagicMock(id="call_1")
    tool_call.function.name = "search_chat_history"
    tool_call.function.arguments = '{"query": "hi"}'
    choice1 = MagicMock()
    choice1.message.tool_calls = [tool_call]
    choice1.message.to_dict.return_value = {"role": "assistant", "tool_calls": []}
    resp1 = MagicMock(choices=[choice1], usage=_make_usage(prompt=120, completion=30, cached=0))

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
                llm_config=_llm_cfg(),
            )

    assert not hasattr(agent, "last_response")
    partial = getattr(exc_info.value, "partial_usage_records", None)
    assert partial is not None and len(partial) == 1
    assert partial[0].prompt_tokens == 120 and partial[0].completion_tokens == 30


@pytest.mark.asyncio
async def test_agent_concurrent_vision_adapter_injection_and_usage_isolated():
    """共享 AgentService/VisionService 并发看图时，<image_content> 正确注入且各请求用量严格隔离。"""
    session_factory = FakeSessionFactory(AsyncMock())
    agent = AgentService()
    captured_main_prompts: dict[str, str] = {}
    vision_started = 0
    both_in_vision = asyncio.Event()

    async def fake_acompletion(req):
        nonlocal vision_started
        model = req.model
        if model in ("vision-a", "vision-b"):
            vision_started += 1
            if vision_started == 2:
                both_in_vision.set()
            await asyncio.wait_for(both_in_vision.wait(), timeout=1.0)
            resp = MagicMock(choices=[MagicMock(message=MagicMock(content="图A描述" if model == "vision-a" else "图B描述"))])
            resp.usage = _make_usage(prompt=100 if model == "vision-a" else 500, completion=10 if model == "vision-a" else 50, cached=0)
            return resp
        user_msg = [m for m in req.messages if m.get("role") == "user"][-1]
        captured_main_prompts[model] = user_msg["content"]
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
            mode="adapter", model="vision-a", api_key="sk-va",
            pricing=ModelPricing("VisA", "vision-a", input_price_per_m=1000.0, output_price_per_m=1000.0),
        ),
    )
    cfg_b = _llm_cfg(
        model="model-b",
        pricing=ModelPricing("ProvB", "model-b", input_price_per_m=1000.0, output_price_per_m=1000.0),
        vision=ResolvedVisionConfig(
            mode="adapter", model="vision-b", api_key="sk-vb",
            pricing=ModelPricing("VisB", "vision-b", input_price_per_m=1000.0, output_price_per_m=1000.0),
        ),
    )

    with (
        patch("src.services.agent.llm_complete", side_effect=fake_acompletion),
        patch("src.services.vision.llm_complete", side_effect=fake_acompletion),
    ):
        res_a, res_b = await asyncio.gather(
            agent.chat(
                session_factory=session_factory, chat_id=1, chat_title="Group A", timezone_str="Asia/Shanghai",
                user_query="看图A", recent_context=[], llm_config=cfg_a, image_data_url="data:image/jpeg;base64,a",
            ),
            agent.chat(
                session_factory=session_factory, chat_id=2, chat_title="Group B", timezone_str="Asia/Shanghai",
                user_query="看图B", recent_context=[], llm_config=cfg_b, image_data_url="data:image/jpeg;base64,b",
            ),
        )

    assert res_a == "回答A" and res_b == "回答B"
    assert isinstance(captured_main_prompts["model-a"], str)
    assert "<image_content>" in captured_main_prompts["model-a"] and "图A描述" in captured_main_prompts["model-a"]
    assert "<image_content>" in captured_main_prompts["model-b"] and "图B描述" in captured_main_prompts["model-b"]
    assert [r.model_key for r in res_a.usage_records] == ["vision-a", "model-a"]
    assert res_a.prompt_tokens == 300 and res_a.completion_tokens == 30
    assert [r.model_key for r in res_b.usage_records] == ["vision-b", "model-b"]
    assert res_b.prompt_tokens == 1300 and res_b.completion_tokens == 130


@pytest.mark.asyncio
async def test_agent_vision_adapter_partial_usage_preserved_on_main_llm_failure():
    """视觉调用成功但主模型报错时，已产生的视觉模型用量仍挂到异常 partial_usage_records。"""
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
    assert partial[0].model_key == "vl-model" and partial[0].prompt_tokens == 300
    assert isinstance(partial[0], LLMCallUsage)
