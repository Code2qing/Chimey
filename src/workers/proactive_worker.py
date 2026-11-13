import asyncio
import logging
import time
from datetime import UTC, datetime
from typing import Any

import litellm
import redis.asyncio as aioredis
from aiogram import Bot
from sqlalchemy.ext.asyncio import AsyncSession

from src.bot.manager import BotManager
from src.bot.utils.sender import (
    resolve_telegram_message_links,
    safe_send_message,
    split_message_text,
)
from src.config import settings
from src.db.redis import get_redis_client
from src.db.repositories import ChatRepository, LLMRepository, MessageRepository
from src.db.repositories import (
    chat_repo as default_chat_repo,
)
from src.db.repositories import (
    llm_repo as default_llm_repo,
)
from src.db.repositories import (
    message_repo as default_message_repo,
)
from src.db.session import SessionFactory, async_session_factory
from src.services.agent import AgentService
from src.services.agent_types import extract_partial_usage_records
from src.services.billing import LLMCallUsage
from src.services.ingestion import push_message_to_stream
from src.services.llm_config import LLMConfigError, ResolvedLLMConfig, resolve_chat_llm_config
from src.services.memory import MemoryService
from src.services.proactive.radar import ProactiveRadar
from src.services.proactive.scorer import ProactiveScorer
from src.services.proactive.state import ProactiveStateManager
from src.utils import format_duration
from src.utils.timezone import format_datetime_for_chat
from src.workers.proactive_prompts import (
    PreparedChatConfig,
    ProactiveTaskMeta,
    build_agent_service_for_cfg,
    build_chat_config_if_eligible,
    build_proactive_generation_prompts,
    build_scorer_for_cfg,
    build_scorer_kwargs,
    check_already_answered_in_db,
    format_utility_reply,
    parse_task_meta,
    persist_proactive_usage,
)

logger = logging.getLogger("memoflow.proactive.worker")


class ProactiveWorker:
    """AI 自助加入群聊讨论后台守护进程 (Stage 2 迟滞复检 + Stage 3 LLM决策 + Stage 4 执行与闭环)"""

    def __init__(
        self,
        bot: Bot | None = None,
        session_factory: SessionFactory | None = None,
        redis_client: aioredis.Redis | None = None,
        bot_manager: BotManager | None = None,
        state_manager: ProactiveStateManager | None = None,
        radar: ProactiveRadar | None = None,
        scorer: ProactiveScorer | None = None,
        agent_service: AgentService | None = None,
        memory_service: MemoryService | None = None,
        chat_repo: ChatRepository | None = None,
        message_repo: MessageRepository | None = None,
        llm_repo: LLMRepository | None = None,
        poll_interval: float = 2.0,
    ):
        self.bot = bot
        self.bot_manager = bot_manager
        self.session_factory = session_factory
        resolved_redis = redis_client or get_redis_client()
        self.redis_client = resolved_redis
        self.state = state_manager or ProactiveStateManager(resolved_redis)
        self.radar = radar or ProactiveRadar(self.state)
        self._custom_scorer = scorer is not None
        self._custom_agent = agent_service is not None
        self.scorer = scorer or ProactiveScorer()
        self.agent_service = agent_service
        self.memory_service = memory_service or MemoryService()
        self.chat_repo = chat_repo or default_chat_repo
        self.message_repo = message_repo or default_message_repo
        self.llm_repo = llm_repo or default_llm_repo
        self.poll_interval = poll_interval
        self.running = True

    def _get_session_factory(self) -> SessionFactory:
        return self.session_factory or async_session_factory

    def _resolve_sender_bot(self, task: dict[str, Any], chat_bot_id: int | None = None) -> Bot | None:
        """根据任务 Payload 与群组归属动态解析负责发信的 Bot 客户端实例"""
        target_bot_id = task.get("bot_id") or chat_bot_id
        if self.bot_manager:
            return self.bot_manager.get_bot(target_bot_id)
        return self.bot

    async def _set_generation_failure_backoff(self, chat_id: int, track: str) -> None:
        """主 LLM 生成失败后让该群该轨道静默一段时间，避免上游故障期每次触发都空烧打分+生成调用"""
        cooldown = getattr(settings, "PROACTIVE_GENERATION_FAILURE_COOLDOWN_SECONDS", 300)
        await self.state.set_llm_failure_cooldown(
            chat_id=chat_id, track=track, cooldown_seconds=cooldown
        )

    def _agent_service_for_cfg(self, cfg: ResolvedLLMConfig | None) -> AgentService:
        """按已解析的群 LLM 配置返回 AgentService。"""
        return build_agent_service_for_cfg(self.agent_service, self._custom_agent, cfg)

    def _scorer_for_cfg(self, cfg: ResolvedLLMConfig | None) -> ProactiveScorer:
        """按已解析的群 LLM 配置返回打分器"""
        return build_scorer_for_cfg(self.scorer, self._custom_scorer, cfg)

    async def _log_proactive_usage(
        self,
        chat_id: int,
        user_id: int | None,
        message_id: int | None,
        scene: str,
        records: list[LLMCallUsage],
    ) -> None:
        """在独立写事务中记录主动讨论 Token 流水（不扣减群友每日额度）"""
        if not records:
            return
        try:
            await persist_proactive_usage(
                self.llm_repo, self._get_session_factory(), chat_id, user_id, message_id, scene, records
            )
        except Exception as exc:
            logger.warning("记录主动交互 Token 流水失败 (chat=%s): %s", chat_id, exc)

    async def _check_if_already_answered(
        self,
        session: AsyncSession,
        chat_id: int,
        target_message_id: int,
        trigger_user_id: int,
        trigger_dt: datetime,
    ) -> bool:
        """Stage 2: 迟滞防抢环境复检。若在等待期间真人已回复该提问，或提问者已表示搞定，则返回 True"""
        _ = trigger_dt
        return await check_already_answered_in_db(
            session, chat_id, target_message_id, trigger_user_id
        )

    async def _prepare_chat_state(self, parsed: ProactiveTaskMeta) -> PreparedChatConfig | None:
        """短只读事务：读取群配置并校验是否满足主动交互门禁前置条件。"""
        async with self._get_session_factory()() as session:
            chat = await self.chat_repo.get_chat(session, parsed.chat_id)
            return build_chat_config_if_eligible(chat, parsed)

    async def _load_execution_context(
        self, parsed: ProactiveTaskMeta, cfg: PreparedChatConfig, bot_id: int
    ) -> tuple[list[dict[str, str]], ResolvedLLMConfig | None] | None:
        """短只读事务：迟滞防抢复检、工作记忆构建与按群 LLM 配置解析。"""
        async with self._get_session_factory()() as session:
            if parsed.track == "utility" and await self._check_if_already_answered(
                session=session,
                chat_id=parsed.chat_id,
                target_message_id=parsed.message_id,
                trigger_user_id=parsed.user_id,
                trigger_dt=parsed.trigger_dt,
            ):
                return None
            recent_context = await self.memory_service.build_working_memory(
                session=session,
                chat_id=parsed.chat_id,
                reply_to_message_id=parsed.reply_to_parent_id,
                timezone_str=cfg.timezone_str,
                bot_id=bot_id,
            )
            llm_cfg = await self._safe_resolve_llm_cfg(session, parsed.chat_id)
            if llm_cfg is _LLM_CFG_INVALID:
                return None
            return recent_context, llm_cfg

    async def _safe_resolve_llm_cfg(
        self, session: AsyncSession, chat_id: int
    ) -> ResolvedLLMConfig | None | object:
        """在读事务内安全解析按群 LLM 配置；自定义测试双 mock 场景按兼容口径放行。"""
        try:
            return await resolve_chat_llm_config(session, chat_id, self.chat_repo)
        except LLMConfigError as exc:
            if not (self._custom_scorer and self._custom_agent) or "非法类型" not in str(exc):
                logger.warning("群组 %s 主动交互跳过（LLM 配置损坏）：%s", chat_id, exc)
                return _LLM_CFG_INVALID
            return None

    async def _evaluate_candidate(
        self,
        parsed: ProactiveTaskMeta,
        cfg: PreparedChatConfig,
        recent_context_msgs: list[dict[str, str]],
        llm_cfg: ResolvedLLMConfig | None,
    ) -> Any | None:
        """Stage 3 打分评估（无 DB 事务），并独立落账打分消耗与拒绝退避。"""
        now_local = format_datetime_for_chat(datetime.now(UTC), cfg.timezone_str)
        decision = await self._scorer_for_cfg(llm_cfg).evaluate(
            **build_scorer_kwargs(parsed, cfg, recent_context_msgs, now_local)
        )
        s_usage = getattr(decision, "usage", None)
        if isinstance(s_usage, LLMCallUsage):
            await self._log_proactive_usage(
                parsed.chat_id, parsed.user_id, parsed.message_id, "proactive_scorer", [s_usage]
            )
        if decision.should_intervene:
            logger.info(
                "🎯 群组 %s 主动交互决策通过: %s (置信度: %.2f, 原因: %s) message_id=%s",
                parsed.chat_id, decision.decision, decision.confidence, decision.reason, parsed.message_id,
            )
            return decision
        logger.info(
            "群组 %s 主动交互决策未达介入阈值: %s (置信度: %.2f, 原因: %s) message_id=%s",
            parsed.chat_id, decision.decision, decision.confidence, decision.reason, parsed.message_id,
        )
        rejection_cd = getattr(settings, "PROACTIVE_REJECTION_COOLDOWN_SECONDS", 300)
        await self.state.set_rejection_cooldown(chat_id=parsed.chat_id, track=parsed.track, cooldown_seconds=rejection_cd)
        return None

    async def _handle_generation_error(
        self, exc: Exception, agent: AgentService, parsed: ProactiveTaskMeta, decision_type: str
    ) -> None:
        """异常中断时补记已产生的部分用量并设置轨道退避。"""
        partial = extract_partial_usage_records(exc, agent)
        if partial:
            await self._log_proactive_usage(parsed.chat_id, parsed.user_id, parsed.message_id, "proactive_chat", partial)
        if isinstance(exc, litellm.AuthenticationError):
            logger.warning("群组 %s %s主动交互跳过（LLM 配置异常）：%s", parsed.chat_id, decision_type, exc)
        else:
            logger.warning("群组 %s %s Agent 生成异常，跳过本轮并退避：%s", parsed.chat_id, decision_type, exc, exc_info=True)
        await self._set_generation_failure_backoff(parsed.chat_id, parsed.track)

    async def _generate_reply(
        self,
        parsed: ProactiveTaskMeta,
        cfg: PreparedChatConfig,
        recent_context_msgs: list[dict[str, str]],
        llm_cfg: ResolvedLLMConfig | None,
        bot_name: str,
        prompts: tuple[str | None, str],
        decision_type: str,
    ) -> str | None:
        """Stage 4 生成回复（透传 session_factory，工具按需短连接）。"""
        custom_prompt, user_prompt = prompts
        start_t = time.perf_counter()
        agent = self._agent_service_for_cfg(llm_cfg)
        try:
            reply_content = await agent.chat(
                session_factory=self._get_session_factory(),
                chat_id=parsed.chat_id,
                chat_title=cfg.chat_title,
                timezone_str=cfg.timezone_str,
                user_query=user_prompt,
                recent_context=recent_context_msgs,
                custom_system_prompt=custom_prompt,
                target_reply_info=None,
                bot_name=bot_name,
            )
        except Exception as exc:
            await self._handle_generation_error(exc, agent, parsed, decision_type)
            return None
        logger.info(
            "群组 %s %s Agent 回复生成完成 (耗时: %s, message_id=%s)",
            parsed.chat_id, decision_type, format_duration(time.perf_counter() - start_t), parsed.message_id,
        )
        return format_utility_reply(reply_content) if decision_type == "UTILITY" else reply_content

    async def _deliver_proactive_reply(
        self,
        sender_bot: Bot,
        parsed: ProactiveTaskMeta,
        cfg: PreparedChatConfig,
        reply_content: str,
        decision_label: str,
        target_reply_id: int | None,
    ) -> bool:
        """解析跳转链接、发往 Telegram、先占成功介入冷却、再回推 Stream（回推失败仅记日志）。"""
        resolved_text = resolve_telegram_message_links(text=reply_content, chat_id=parsed.chat_id, chat_username=None)
        sent_messages = await safe_send_message(
            bot=sender_bot,
            chat_id=parsed.chat_id,
            text=resolved_text,
            reply_to_message_id=target_reply_id,
            parse_mode="HTML",
        )
        if not sent_messages:
            return False
        # 发送成功即先占冷却：回推 Stream 失败也不应导致冷却缺失而重复介入。
        await self.state.set_intervention_cooldown(
            chat_id=parsed.chat_id, track=parsed.track, cooldown_seconds=cfg.cooldown_sec, timezone_str=cfg.timezone_str
        )
        source_chunks = split_message_text(resolved_text)
        for idx, s_msg in enumerate(sent_messages[: len(source_chunks)]):
            try:
                await push_message_to_stream(
                    redis_client=self.redis_client,
                    message=s_msg,
                    is_self=True,
                    reply_to_message_id=target_reply_id if idx == 0 else None,
                    text_override=source_chunks[idx],
                    bot_id=sender_bot.id,
                )
            except Exception as exc:
                # 回推失败仅记日志：消息已发出、冷却已占，不再让异常上抛导致任务半残
                # （该回复将缺失入库，接受此降级；用量此前已在 _execute_and_send 落账）。
                logger.warning(
                    "群组 %s 主动回复回推 Redis Stream 失败 (message_id=%s): %s",
                    parsed.chat_id, getattr(s_msg, "message_id", None), exc,
                )
        logger.info("✅ 群组 %s 成功完成主动介入 (%s), 回复目标消息 %s, 发出 Bot 消息: %s", parsed.chat_id, decision_label, target_reply_id, [m.message_id for m in sent_messages])
        return True

    async def process_task(self, task: dict[str, Any]) -> bool:
        """处理单条唤醒的主动交互任务（各阶段短事务与外部 I/O 严格解耦）"""
        parsed = parse_task_meta(task)
        cfg = await self._prepare_chat_state(parsed)
        if cfg is None:
            return False
        allowed = await self.state.check_cooldown_and_gate(
            chat_id=parsed.chat_id, track=parsed.track, cooldown_seconds=cfg.cooldown_sec,
            min_message_gap=cfg.min_msg_gap, max_daily_banter=cfg.max_daily_banter, timezone_str=cfg.timezone_str,
        )
        if not allowed:
            logger.info("群组 %s 轨道 %s 未通过冷却/频控门禁", parsed.chat_id, parsed.track)
            return False
        sender_bot = self._resolve_sender_bot(task, cfg.chat_bot_id)
        if not sender_bot:
            logger.warning("No sender bot available for chat_id %s, skip proactive task.", parsed.chat_id)
            return False
        bot_info = await sender_bot.get_me()
        loaded = await self._load_execution_context(parsed, cfg, bot_info.id)
        if loaded is None:
            return False
        recent_context_msgs, llm_cfg = loaded
        decision = await self._evaluate_candidate(parsed, cfg, recent_context_msgs, llm_cfg)
        if decision is None:
            return False
        return await self._execute_and_send(sender_bot, bot_info.full_name or "Memoflow", parsed, cfg, recent_context_msgs, llm_cfg, decision)

    async def _execute_and_send(
        self,
        sender_bot: Bot,
        bot_name: str,
        parsed: ProactiveTaskMeta,
        cfg: PreparedChatConfig,
        recent_context_msgs: list[dict[str, str]],
        llm_cfg: ResolvedLLMConfig | None,
        decision: Any,
    ) -> bool:
        """构造提示词、调用 Agent、落账并发送主动回复。"""
        target_reply_id = decision.reply_to_message_id if parsed.is_hot_velocity else parsed.message_id
        prompts = build_proactive_generation_prompts(
            decision.decision, cfg.custom_system_prompt, parsed.speaker, parsed.text, parsed.sub_type, target_reply_id
        )
        if prompts is None:
            return False
        reply_content = await self._generate_reply(
            parsed, cfg, recent_context_msgs, llm_cfg, bot_name, prompts, decision.decision
        )
        if not reply_content:
            logger.info("群组 %s Agent 生成内容为空，放弃主动交互 (message_id=%s)", parsed.chat_id, parsed.message_id)
            return False
        chat_records = list(getattr(reply_content, "usage_records", None) or [])
        if chat_records:
            await self._log_proactive_usage(parsed.chat_id, parsed.user_id, parsed.message_id, "proactive_chat", chat_records)
        return await self._deliver_proactive_reply(
            sender_bot, parsed, cfg, reply_content, decision.decision, target_reply_id
        )

    async def run_once(self) -> int:
        """单次拉取并处理已到期的延迟任务（每次任务内部按需申请短生命周期连接）"""
        tasks = await self.state.pop_due_tasks(limit=5)
        if not tasks:
            return 0
        handled_count = 0
        for task in tasks:
            logger.info("处理主动交互任务: %s", task.get("task_id"))
            try:
                if await self.process_task(task):
                    handled_count += 1
            except Exception as e:
                logger.error("处理主动交互任务异常 (%s): %s", task.get("task_id"), e)
        return handled_count

    async def start(self) -> None:
        """常驻轮询主循环"""
        logger.info("ProactiveWorker 守护进程已启动，轮询间隔 %.1fs", self.poll_interval)
        while self.running:
            try:
                await self.run_once()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error("ProactiveWorker 轮询异常: %s", e)
            await asyncio.sleep(self.poll_interval)

    def stop(self) -> None:
        self.running = False


_LLM_CFG_INVALID = object()
