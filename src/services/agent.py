import json
import logging
import time
from typing import Any

import litellm

from src.config import settings
from src.db.session import SessionFactory, async_session_factory
from src.services.agent_prompt import (
    build_agent_system_prompt,
    format_user_query_message,
    wrap_recent_context,
)
from src.services.agent_types import (
    AgentChatResponse,
    _UsageAccumulator,
    clean_bot_response,
    get_cached_tokens,
    normalize_agent_model_name,
)
from src.services.billing import LLMCallUsage, ModelPricing, build_call_usage
from src.services.search import HybridSearchService
from src.services.tools import WebSearchService, dispatch_tool_call, get_tools_schema
from src.services.vision import VisionService, resolve_effective_vision_mode
from src.utils import format_duration

logger = logging.getLogger("memoflow.agent")

_clean_bot_response = clean_bot_response
_get_cached_tokens = get_cached_tokens

__all__ = ["AgentChatResponse", "AgentService", "prepare_agent_user_message"]


async def prepare_agent_user_message(
    formatted_query: str,
    image_data_url: str | None,
    main_model: str = "",
    vision_service: VisionService | None = None,
    vision_mode: str | None = None,
    supports_vision: bool = False,
) -> dict[str, Any]:
    """根据多模态视觉策略，装配 user 消息 payload (纯文本、多模态数组或降级提示)"""
    if not image_data_url:
        return {"role": "user", "content": formatted_query}

    mode = vision_mode or resolve_effective_vision_mode(
        main_supports_vision=supports_vision,
        has_vision_adapter=(vision_service is not None),
    )
    if mode == "adapter":
        svc = vision_service or VisionService()
        image_content_block = await svc.describe_image(image_data_url, user_query=formatted_query)
        return {"role": "user", "content": f"{formatted_query}\n\n{image_content_block}"}

    if mode == "direct":
        return {
            "role": "user",
            "content": [
                {"type": "text", "text": formatted_query},
                {"type": "image_url", "image_url": {"url": image_data_url}},
            ],
        }

    unsupported_hint = (
        "\n\n[系统提示：用户发送了图片，但当前系统配置的主模型为纯文本模型且未配置独立视觉模型，"
        "无法查看图片内容。请向用户委婉说明无法看图并尝试基于已知文字回答。]"
    )
    return {"role": "user", "content": f"{formatted_query}{unsupported_hint}"}


def _attach_partial_usage(exc: Exception, tracker: _UsageAccumulator) -> None:
    """将中断前已产生的 LLM/Vision 用量账单挂载至异常对象，避免可变实例状态并发串扰。"""
    if tracker.records and not hasattr(exc, "partial_usage_records"):
        exc.partial_usage_records = list(tracker.records)  # type: ignore[attr-defined]


class AgentService:
    """Bounded ReAct 智能体核心调度服务

    - 时空感知：动态注入当前现实系统时间与时区，指导模型自主换算绝对时间戳
    - 严格安全沙箱：绑定后端 chat_id，并使用 <untrusted_chat_history> 强隔离外部群聊内容
    - 受控循环：最多执行 max_iterations 轮工具多跳查询，防止死循环与 Token 暴增
    """

    def __init__(
        self,
        model: str = "openai/deepseek-chat",
        api_base: str = "https://api.deepseek.com/v1",
        api_key: str = "",
        max_iterations: int = settings.LLM_MAX_ITERATIONS,
        reasoning_effort: str | None = None,
        search_service: HybridSearchService | None = None,
        enable_web_search: bool = settings.WEB_SEARCH_ENABLED,
        web_search_service: WebSearchService | None = None,
        vision_service: VisionService | None = None,
        vision_mode: str | None = None,
        supports_vision: bool = False,
        pricing: ModelPricing | None = None,
    ):
        self.model = normalize_agent_model_name(model, api_base)
        self.api_base = api_base
        self.api_key = api_key
        self.max_iterations = max_iterations
        self.reasoning_effort = reasoning_effort
        self.search_service = search_service
        self.enable_web_search = enable_web_search
        self.web_search_service = web_search_service
        self.vision_service = vision_service
        self.vision_mode = vision_mode
        self.supports_vision = supports_vision
        self.pricing = pricing

    def _build_completion_kwargs(
        self, messages: list[dict[str, Any]], active_tools: list[dict[str, Any]]
    ) -> dict[str, Any]:
        call_kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "tools": active_tools,
            "tool_choice": "auto",
            "api_base": self.api_base,
            "api_key": self.api_key or "sk-dummy",
        }
        if self.reasoning_effort:
            call_kwargs["reasoning_effort"] = self.reasoning_effort
        return call_kwargs

    def _init_tracker(self, image_data_url: str | None) -> _UsageAccumulator:
        tracker = _UsageAccumulator()
        if image_data_url and self.vision_service is not None:
            v_usage = getattr(self.vision_service, "last_usage", None)
            if isinstance(v_usage, LLMCallUsage):
                tracker.add(v_usage)
        return tracker

    def _record_usage(
        self, response: Any, tracker: _UsageAccumulator, chat_id: int, label: str
    ) -> None:
        if not (hasattr(response, "usage") and response.usage):
            return
        usage = build_call_usage(
            response, self.pricing, model_fallback=self.model, scene="agent_chat"
        )
        tracker.add(usage)
        logger.info(
            "🧠 [LLM Call] Chat: %s | %s | prompt=%d (cached=%d) completion=%d | credits=%.4f",
            chat_id, label, usage.prompt_tokens, usage.cached_tokens, usage.completion_tokens, usage.credits_cost,
        )

    def _parse_tool_args(self, raw_args: str) -> dict[str, Any]:
        try:
            return json.loads(raw_args)
        except Exception:
            return {}

    async def _run_tool_call(
        self, session_factory: SessionFactory, chat_id: int, tool_call: Any, timezone_str: str
    ) -> tuple[dict[str, Any], float]:
        func_name = tool_call.function.name
        args = self._parse_tool_args(tool_call.function.arguments)
        logger.info("🛠️ [Tool Invoking] Chat: %s | Tool: %s | Args: %s", chat_id, func_name, json.dumps(args, ensure_ascii=False))
        t_start = time.perf_counter()
        try:
            tool_result = await dispatch_tool_call(
                session_factory=session_factory, chat_id=chat_id, func_name=func_name,
                args=args, timezone_str=timezone_str, search_service=self.search_service,
                web_search_service=self.web_search_service,
            )
            t_elapsed = time.perf_counter() - t_start
            logger.info("🛠️ [Tool Executed] Chat: %s | Tool: %s | Time: %s", chat_id, func_name, format_duration(t_elapsed))
            return tool_result, t_elapsed
        except Exception as e:
            t_elapsed = time.perf_counter() - t_start
            logger.error("❌ [Tool Execution Failed] Chat: %s | Tool: %s | Time: %s | Error: %s", chat_id, func_name, format_duration(t_elapsed), e, exc_info=True)
            return {"error": f"工具 {func_name} 执行失败 ({e})。请直接根据当前已知信息回答，或尝试其它时间/关键词条件进行查询。"}, t_elapsed

    async def _execute_tool_batch(
        self,
        session_factory: SessionFactory,
        chat_id: int,
        tool_calls: list[Any],
        timezone_str: str,
        messages: list[dict[str, Any]],
        tools_invoked: list[str],
    ) -> float:
        """顺序执行本轮产出的工具调用，每次 DB 工具仅持独立短只读会话"""
        batch_time = 0.0
        for tool_call in tool_calls:
            func_name = tool_call.function.name
            tools_invoked.append(func_name)
            tool_result, t_elapsed = await self._run_tool_call(
                session_factory, chat_id, tool_call, timezone_str
            )
            batch_time += t_elapsed
            tag = "untrusted_web_search_results" if func_name == "web_search" else "untrusted_chat_history"
            result_str = json.dumps(tool_result, ensure_ascii=False)
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tool_call.id,
                    "name": func_name,
                    "content": f"<{tag}>\n{result_str}\n</{tag}>",
                }
            )
        return batch_time

    async def _build_initial_messages(
        self,
        chat_id: int,
        chat_title: str,
        timezone_str: str,
        user_query: str,
        recent_context: list[dict[str, str]],
        custom_system_prompt: str | None,
        sender_name: str | None,
        current_message_id: int | None,
        target_reply_info: dict[str, Any] | None,
        bot_name: str,
        image_data_url: str | None,
    ) -> list[dict[str, Any]]:
        system_prompt, current_time_str = build_agent_system_prompt(
            bot_name=bot_name, chat_title=chat_title, chat_id=chat_id,
            timezone_str=timezone_str, custom_system_prompt=custom_system_prompt,
        )
        formatted_query = format_user_query_message(
            user_query=user_query, current_time_str=current_time_str,
            sender_name=sender_name, current_message_id=current_message_id,
            target_reply_info=target_reply_info,
        )
        user_message = await prepare_agent_user_message(
            formatted_query=formatted_query, image_data_url=image_data_url,
            main_model=self.model, vision_service=self.vision_service,
            vision_mode=self.vision_mode, supports_vision=self.supports_vision,
        )
        return [{"role": "system", "content": system_prompt}, *wrap_recent_context(recent_context), user_message]

    def _finalize_result(
        self,
        prefix: str, chat_id: int, chat_title: str, rounds_executed: int,
        start_time: float, total_llm_time: float, total_tool_time: float,
        tools_invoked: list[str], tracker: _UsageAccumulator,
        content: str | None, empty_fallback: str, finish_reason: Any = None,
    ) -> AgentChatResponse:
        total_tokens = tracker.prompt_tokens + tracker.completion_tokens
        finish_suffix = f" | Finish reason: {finish_reason}" if finish_reason is not None else ""
        logger.info(
            f'🎯 [{prefix}] Chat: %s ("%s") | Rounds: %d/%d | Time: %s (LLM: %s, Tools: %s) | '
            "Tools called: %s | Tokens: %d (prompt=%d, cached=%d, completion=%d) | Credits: %.4f"
            f"{finish_suffix}",
            chat_id, chat_title, rounds_executed, self.max_iterations,
            format_duration(time.perf_counter() - start_time),
            format_duration(total_llm_time), format_duration(total_tool_time),
            tools_invoked or "None", total_tokens, tracker.prompt_tokens,
            tracker.cached_tokens, tracker.completion_tokens, tracker.credits,
        )
        cleaned = _clean_bot_response(content)
        if not cleaned and finish_reason is not None:
            logger.warning("⚠️ [Empty Response] Chat: %s | Finish reason: %s", chat_id, finish_reason)
        return tracker.to_response(cleaned or empty_fallback)

    async def _call_completion(
        self, messages: list[dict[str, Any]], active_tools: list[dict[str, Any]],
        tracker: _UsageAccumulator, chat_id: int, label: str,
    ) -> tuple[Any, float]:
        t_start = time.perf_counter()
        response = await litellm.acompletion(**self._build_completion_kwargs(messages, active_tools))
        elapsed = time.perf_counter() - t_start
        self._record_usage(response, tracker, chat_id, label)
        return response, elapsed

    async def _run_react_loop(
        self,
        factory: SessionFactory,
        chat_id: int,
        timezone_str: str,
        messages: list[dict[str, Any]],
        active_tools: list[dict[str, Any]],
        tracker: _UsageAccumulator,
    ) -> tuple[int, float, float, list[str], Any | None]:
        """执行 Bounded ReAct 多轮循环，直到模型停止调用工具或触达最大轮数上限。"""
        total_llm_time, total_tool_time, rounds_executed = 0.0, 0.0, 0
        tools_invoked: list[str] = []
        for _ in range(self.max_iterations):
            rounds_executed += 1
            response, llm_elapsed = await self._call_completion(
                messages, active_tools, tracker, chat_id, f"Round {rounds_executed}"
            )
            total_llm_time += llm_elapsed
            response_msg = response.choices[0].message
            messages.append(response_msg.to_dict())
            if not response_msg.tool_calls:
                return rounds_executed, total_llm_time, total_tool_time, tools_invoked, response
            total_tool_time += await self._execute_tool_batch(
                factory, chat_id, response_msg.tool_calls, timezone_str, messages, tools_invoked
            )
        return rounds_executed, total_llm_time, total_tool_time, tools_invoked, None

    async def _run_react_and_finalize(
        self,
        factory: SessionFactory,
        chat_id: int,
        chat_title: str,
        timezone_str: str,
        messages: list[dict[str, Any]],
        tracker: _UsageAccumulator,
        start_time: float,
    ) -> AgentChatResponse:
        """执行 ReAct 循环并汇总最终响应（含触达最大轮数时的收尾总结）。"""
        active_tools = get_tools_schema(enable_web_search=self.enable_web_search)
        rounds_executed, llm_t, tool_t, tools_invoked, done_resp = await self._run_react_loop(
            factory, chat_id, timezone_str, messages, active_tools, tracker
        )
        if done_resp is not None:
            return self._finalize_result(
                "Agent Completed", chat_id, chat_title, rounds_executed, start_time, llm_t, tool_t,
                tools_invoked, tracker, done_resp.choices[0].message.content,
                "抱歉，此类问题我无法回答，换个问法试试吧。",
                finish_reason=getattr(done_resp.choices[0], "finish_reason", None),
            )
        messages.append({
            "role": "user",
            "content": "[系统提示] 已达到最大查询步数。请基于以上工具查询结果，直接给出你的最终回答（不要调用工具，直接输出文本；若信息不足请如实说明）。",
        })
        final_summary, final_llm_t = await self._call_completion(
            messages, active_tools, tracker, chat_id, "Final summary"
        )
        return self._finalize_result(
            "Agent Completed (Max Rounds Reached)", chat_id, chat_title, rounds_executed,
            start_time, llm_t + final_llm_t, tool_t, tools_invoked, tracker,
            final_summary.choices[0].message.content,
            "未能收集到足够信息以回答此问题，请尝试更换时间范围或关键词后再次提问。",
        )

    async def chat(
        self,
        session_factory: SessionFactory | None,
        chat_id: int,
        chat_title: str,
        timezone_str: str,
        user_query: str,
        recent_context: list[dict[str, str]],
        custom_system_prompt: str | None = None,
        sender_name: str | None = None,
        current_message_id: int | None = None,
        target_reply_info: dict[str, Any] | None = None,
        bot_name: str = "Memoflow",
        image_data_url: str | None = None,
    ) -> AgentChatResponse:
        factory = session_factory or async_session_factory
        messages = await self._build_initial_messages(
            chat_id, chat_title, timezone_str, user_query, recent_context,
            custom_system_prompt, sender_name, current_message_id, target_reply_info, bot_name, image_data_url,
        )
        tracker = self._init_tracker(image_data_url)
        try:
            return await self._run_react_and_finalize(
                factory, chat_id, chat_title, timezone_str, messages, tracker, time.perf_counter()
            )
        except Exception as exc:
            _attach_partial_usage(exc, tracker)
            raise
