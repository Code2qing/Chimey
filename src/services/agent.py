import json
import logging
import time
from typing import Any

from src.db.session import SessionFactory, async_session_factory
from src.i18n import t
from src.services.agent_prompt import (
    build_agent_system_prompt,
    build_runtime_time_message,
    format_user_query_message,
    wrap_recent_context,
)
from src.services.agent_types import AgentChatResponse, _UsageAccumulator
from src.services.billing import LLMCallUsage
from src.services.global_config import get_global_config
from src.services.global_config_schema import normalize_chat_max_iterations
from src.services.llm import LLMCompletionRequest, llm_complete
from src.services.llm_types import ResolvedLLMConfig, normalize_model_name
from src.services.tools import dispatch_tool_call, get_tools_schema
from src.services.tts.script import build_tts_prompt_section
from src.services.tts.types import ResolvedTTSConfig
from src.services.user_memory.constants import mode_is_enabled
from src.services.user_memory.guard import escape_prompt_delimiters
from src.services.user_memory.service import TurnMemoryContext
from src.services.vision import resolve_effective_vision_mode, vision_service
from src.utils import format_duration

logger = logging.getLogger("chimey.agent")

__all__ = ["AgentChatResponse", "AgentService", "agent_service"]


class AgentService:
    """Bounded ReAct 智能体核心调度服务（无状态，按次接收 ResolvedLLMConfig）。"""

    def __init__(
        self,
        max_iterations: int | None = None,
        enable_web_search: bool | None = None,
    ):
        self._max_iterations = max_iterations
        self._enable_web_search = enable_web_search

    @property
    def max_iterations(self) -> int:
        if self._max_iterations is not None:
            return self._max_iterations
        return get_global_config().llm_max_iterations

    def _resolve_effective_max_iterations(self, max_iterations: int | None) -> int:
        """解析单次调用生效的最大迭代轮数，拦截非正整数/布尔值并安全回退默认值。"""
        normalized = normalize_chat_max_iterations(max_iterations)
        return normalized if normalized is not None else self.max_iterations

    @property
    def enable_web_search(self) -> bool:
        if self._enable_web_search is not None:
            return self._enable_web_search
        return get_global_config().web_search_enabled

    async def prepare_user_message(
        self,
        formatted_query: str,
        image_data_url: str | None,
        llm_config: ResolvedLLMConfig,
    ) -> tuple[dict[str, Any], LLMCallUsage | None]:
        """根据多模态视觉策略，装配 user 消息 payload (纯文本、多模态数组或降级提示) 及视觉调用用量。"""
        if not image_data_url:
            return {"role": "user", "content": formatted_query}, None

        vision_cfg = llm_config.vision
        mode = (
            vision_cfg.mode
            if vision_cfg is not None
            else resolve_effective_vision_mode(
                main_supports_vision=llm_config.supports_vision,
                has_vision_adapter=False,
            )
        )
        if mode == "adapter":
            if vision_cfg is None or not vision_cfg.model:
                raise ValueError("视觉 adapter 模式缺少有效的 ResolvedVisionConfig 配置")
            v_result = await vision_service.describe_image(
                image_data_url=image_data_url,
                vision_config=vision_cfg,
                user_query=formatted_query,
            )
            return {
                "role": "user",
                "content": f"{formatted_query}\n\n{v_result.content_block}",
            }, v_result.usage

        if mode == "direct":
            return {
                "role": "user",
                "content": [
                    {"type": "text", "text": formatted_query},
                    {"type": "image_url", "image_url": {"url": image_data_url}},
                ],
            }, None

        unsupported_hint = (
            "\n\n[System note: The user attached an image, but the current main model is text-only "
            "and no standalone vision model is configured. Politely explain that you cannot view "
            "images and help based on the text if possible.]"
        )
        return {"role": "user", "content": f"{formatted_query}{unsupported_hint}"}, None

    async def _build_initial_messages(
        self,
        chat_id: int,
        chat_title: str,
        timezone_str: str,
        user_query: str,
        recent_context: list[dict[str, str]],
        llm_config: ResolvedLLMConfig,
        custom_system_prompt: str | None,
        sender_name: str | None,
        current_message_id: int | None,
        quoted_message_info: dict[str, Any] | None,
        bot_name: str,
        image_data_url: str | None,
        tts_config: ResolvedTTSConfig | None = None,
        scene_instruction: str | None = None,
        chat_language: str | None = None,
        sender_user_id: int | None = None,
        user_memory_block: str | None = None,
        group_memory_block: str | None = None,
    ) -> tuple[list[dict[str, Any]], LLMCallUsage | None]:
        tts_section = build_tts_prompt_section(tts_config) if tts_config is not None else None
        runtime_time_msg, current_time_str = build_runtime_time_message(timezone_str)
        system_prompt = build_agent_system_prompt(
            bot_name=bot_name,
            chat_title=chat_title,
            chat_id=chat_id,
            timezone_str=timezone_str,
            custom_system_prompt=custom_system_prompt,
            tts_prompt_section=tts_section,
            scene_instruction=scene_instruction,
            chat_language=chat_language,
        )
        formatted_query = format_user_query_message(
            user_query=user_query,
            current_time_str=current_time_str,
            sender_name=sender_name,
            current_message_id=current_message_id,
            quoted_message_info=quoted_message_info,
            sender_user_id=sender_user_id,
        )
        user_message, vision_usage = await self.prepare_user_message(
            formatted_query=formatted_query,
            image_data_url=image_data_url,
            llm_config=llm_config,
        )
        memory_msgs: list[dict[str, str]] = []
        if group_memory_block:
            memory_msgs.append({"role": "user", "content": group_memory_block})
        if user_memory_block:
            memory_msgs.append({"role": "user", "content": user_memory_block})
        return [
            {"role": "system", "content": system_prompt},
            *wrap_recent_context(recent_context),
            *memory_msgs,
            runtime_time_msg,
            user_message,
        ], vision_usage

    @staticmethod
    def _build_completion_request(
        llm_config: ResolvedLLMConfig,
        messages: list[dict[str, Any]],
        active_tools: list[dict[str, Any]],
    ) -> LLMCompletionRequest:
        """构造传给原生多协议 LLM 客户端的统一请求对象。"""
        clean_model = normalize_model_name(llm_config.model)
        return LLMCompletionRequest(
            protocol=llm_config.protocol,
            model=clean_model,
            messages=messages,
            api_base=llm_config.api_base or "",
            api_key=llm_config.api_key or "sk-dummy",
            tools=active_tools or None,
            tool_choice="auto" if active_tools else None,
            reasoning_effort=llm_config.reasoning_effort,
            timeout=get_global_config().llm_timeout,
        )

    @staticmethod
    def _parse_tool_args(raw_args: str) -> dict[str, Any]:
        try:
            return json.loads(raw_args)
        except Exception:
            return {}

    @classmethod
    async def _run_tool_call(
        cls,
        session_factory: SessionFactory,
        chat_id: int,
        tool_call: Any,
        timezone_str: str,
        turn_memory_ctx: TurnMemoryContext | None = None,
    ) -> tuple[dict[str, Any], float]:
        func_name = tool_call.function.name
        args = cls._parse_tool_args(tool_call.function.arguments)
        logger.info(
            "🛠️ [Tool Invoking] Chat: %s | Tool: %s | Args: %s",
            chat_id,
            func_name,
            json.dumps(args, ensure_ascii=False),
        )
        t_start = time.perf_counter()
        try:
            dispatch_kwargs: dict[str, Any] = {
                "session_factory": session_factory,
                "chat_id": chat_id,
                "func_name": func_name,
                "args": args,
                "timezone_str": timezone_str,
            }
            if turn_memory_ctx is not None:
                dispatch_kwargs["turn_memory_ctx"] = turn_memory_ctx
            tool_result = await dispatch_tool_call(**dispatch_kwargs)
            if turn_memory_ctx is not None:
                turn_memory_ctx.observe_tool_result(func_name, tool_result)
            t_elapsed = time.perf_counter() - t_start
            logger.info(
                "🛠️ [Tool Executed] Chat: %s | Tool: %s | Time: %s",
                chat_id,
                func_name,
                format_duration(t_elapsed),
            )
            return tool_result, t_elapsed
        except Exception as e:
            t_elapsed = time.perf_counter() - t_start
            logger.error(
                "❌ [Tool Execution Failed] Chat: %s | Tool: %s | Time: %s | Error: %s",
                chat_id,
                func_name,
                format_duration(t_elapsed),
                e,
                exc_info=True,
            )
            return {
                "error": (
                    f"工具 {func_name} 执行失败 ({e})。"
                    "请直接根据当前已知信息回答，或尝试其它时间/关键词条件进行查询。"
                )
            }, t_elapsed

    @classmethod
    async def _execute_tool_batch(
        cls,
        session_factory: SessionFactory,
        chat_id: int,
        tool_calls: list[Any],
        timezone_str: str,
        messages: list[dict[str, Any]],
        tools_invoked: list[str],
        turn_memory_ctx: TurnMemoryContext | None = None,
    ) -> float:
        """顺序执行本轮产出的工具调用，每次 DB 工具仅持独立短只读/短写会话。"""
        batch_time = 0.0
        for tool_call in tool_calls:
            func_name = tool_call.function.name
            tools_invoked.append(func_name)
            tool_result, t_elapsed = await cls._run_tool_call(
                session_factory, chat_id, tool_call, timezone_str, turn_memory_ctx=turn_memory_ctx
            )
            batch_time += t_elapsed
            if func_name == "web_search":
                tag = "untrusted_web_search_results"
            elif func_name in ("get_user_memory", "save_user_memory", "delete_user_memory"):
                tag = "untrusted_user_memory"
            else:
                tag = "untrusted_chat_history"
            result_str = escape_prompt_delimiters(json.dumps(tool_result, ensure_ascii=False))
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tool_call.id,
                    "name": func_name,
                    "content": f"<{tag}>\n{result_str}\n</{tag}>",
                }
            )
        return batch_time

    @classmethod
    async def _call_completion(
        cls,
        llm_config: ResolvedLLMConfig,
        messages: list[dict[str, Any]],
        active_tools: list[dict[str, Any]],
        tracker: _UsageAccumulator,
        chat_id: int,
        label: str,
    ) -> tuple[Any, float]:
        t_start = time.perf_counter()
        response = await llm_complete(
            cls._build_completion_request(llm_config, messages, active_tools)
        )
        elapsed = time.perf_counter() - t_start
        tracker.record_completion(response, llm_config, chat_id, label)
        return response, elapsed

    async def _run_react_loop(
        self,
        factory: SessionFactory,
        chat_id: int,
        timezone_str: str,
        messages: list[dict[str, Any]],
        active_tools: list[dict[str, Any]],
        llm_config: ResolvedLLMConfig,
        tracker: _UsageAccumulator,
        max_iterations: int | None = None,
        turn_memory_ctx: TurnMemoryContext | None = None,
    ) -> tuple[int, float, float, list[str], Any | None]:
        """执行 Bounded ReAct 多轮循环，直到模型停止调用工具或触达最大轮数上限。"""
        effective_max = self._resolve_effective_max_iterations(max_iterations)
        total_llm_time, total_tool_time, rounds_executed = 0.0, 0.0, 0
        tools_invoked: list[str] = []
        for _ in range(effective_max):
            rounds_executed += 1
            response, llm_elapsed = await self._call_completion(
                llm_config, messages, active_tools, tracker, chat_id, f"Round {rounds_executed}"
            )
            total_llm_time += llm_elapsed
            response_msg = response.choices[0].message
            messages.append(response_msg.to_dict())
            if not response_msg.tool_calls:
                return rounds_executed, total_llm_time, total_tool_time, tools_invoked, response
            total_tool_time += await self._execute_tool_batch(
                factory,
                chat_id,
                response_msg.tool_calls,
                timezone_str,
                messages,
                tools_invoked,
                turn_memory_ctx=turn_memory_ctx,
            )
        return rounds_executed, total_llm_time, total_tool_time, tools_invoked, None

    async def _run_react_and_finalize(
        self,
        factory: SessionFactory,
        chat_id: int,
        chat_title: str,
        timezone_str: str,
        messages: list[dict[str, Any]],
        llm_config: ResolvedLLMConfig,
        tracker: _UsageAccumulator,
        start_time: float,
        max_iterations: int | None = None,
        chat_language: str | None = None,
        turn_memory_ctx: TurnMemoryContext | None = None,
    ) -> AgentChatResponse:
        """执行 ReAct 循环并汇总最终响应（含触达最大轮数时的收尾总结）。"""
        effective_max = self._resolve_effective_max_iterations(max_iterations)
        mem_read = bool(turn_memory_ctx is not None and mode_is_enabled(turn_memory_ctx.chat_memory_mode))
        mem_write = bool(mem_read and turn_memory_ctx is not None and turn_memory_ctx.allow_write)
        schema_kwargs: dict[str, Any] = {"enable_web_search": self.enable_web_search}
        if mem_read:
            schema_kwargs["enable_user_memory_read"] = True
        if mem_write:
            schema_kwargs["enable_user_memory_write"] = True
        active_tools = get_tools_schema(**schema_kwargs)
        rounds_executed, llm_t, tool_t, tools_invoked, done_resp = await self._run_react_loop(
            factory,
            chat_id,
            timezone_str,
            messages,
            active_tools,
            llm_config,
            tracker,
            max_iterations=effective_max,
            turn_memory_ctx=turn_memory_ctx,
        )
        if done_resp is not None:
            return tracker.finalize_response(
                "Agent Completed",
                chat_id,
                chat_title,
                rounds_executed,
                effective_max,
                start_time,
                llm_t,
                tool_t,
                tools_invoked,
                done_resp.choices[0].message.content,
                t("agent.fallback_refused", chat_language),
                finish_reason=getattr(done_resp.choices[0], "finish_reason", None),
            )
        messages.append(
            {
                "role": "user",
                "content": (
                    "[System note] Maximum tool-calling steps reached. Based on the retrieved "
                    "results above, provide your final answer directly in text without calling "
                    "more tools (if information is insufficient, state so honestly)."
                ),
            }
        )
        final_summary, final_llm_t = await self._call_completion(
            llm_config, messages, active_tools, tracker, chat_id, "Final summary"
        )
        return tracker.finalize_response(
            "Agent Completed (Max Rounds Reached)",
            chat_id,
            chat_title,
            rounds_executed,
            effective_max,
            start_time,
            llm_t + final_llm_t,
            tool_t,
            tools_invoked,
            final_summary.choices[0].message.content,
            t("agent.fallback_max_rounds", chat_language),
        )

    async def chat(
        self,
        session_factory: SessionFactory | None,
        chat_id: int,
        chat_title: str,
        timezone_str: str,
        user_query: str,
        recent_context: list[dict[str, str]],
        llm_config: ResolvedLLMConfig,
        custom_system_prompt: str | None = None,
        sender_name: str | None = None,
        current_message_id: int | None = None,
        quoted_message_info: dict[str, Any] | None = None,
        bot_name: str = "Chimey",
        image_data_url: str | None = None,
        tts_config: ResolvedTTSConfig | None = None,
        scene_instruction: str | None = None,
        max_iterations: int | None = None,
        chat_language: str | None = None,
        sender_user_id: int | None = None,
        user_memory_block: str | None = None,
        group_memory_block: str | None = None,
        turn_memory_context: TurnMemoryContext | None = None,
    ) -> AgentChatResponse:
        """Bounded ReAct 智能体问答主入口。"""
        factory = session_factory or async_session_factory
        if turn_memory_context is not None:
            turn_memory_context.observe_working_memory(recent_context)
        messages, vision_usage = await self._build_initial_messages(
            chat_id,
            chat_title,
            timezone_str,
            user_query,
            recent_context,
            llm_config,
            custom_system_prompt,
            sender_name,
            current_message_id,
            quoted_message_info,
            bot_name,
            image_data_url,
            tts_config=tts_config,
            scene_instruction=scene_instruction,
            chat_language=chat_language,
            sender_user_id=sender_user_id,
            user_memory_block=user_memory_block,
            group_memory_block=group_memory_block,
        )
        tracker = _UsageAccumulator()
        if vision_usage is not None:
            tracker.add(vision_usage)
        try:
            return await self._run_react_and_finalize(
                factory,
                chat_id,
                chat_title,
                timezone_str,
                messages,
                llm_config,
                tracker,
                time.perf_counter(),
                max_iterations=max_iterations,
                chat_language=chat_language,
                turn_memory_ctx=turn_memory_context,
            )
        except Exception as exc:
            tracker.attach_partial_usage(exc)
            raise


agent_service = AgentService()
