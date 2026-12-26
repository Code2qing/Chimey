import asyncio
import logging
import time
from datetime import UTC, datetime
from typing import Any

import redis.asyncio as aioredis
from aiogram import Bot
from sqlalchemy.ext.asyncio import AsyncSession

from src.bot.manager import BotManager
from src.bot.utils.chat_status import (
    get_chat_proactive_config,
    invalidate_chat_proactive_config,
)
from src.bot.utils.sender import (
    resolve_telegram_message_links,
    safe_send_message,
    split_message_text,
)
from src.bot.utils.voice_delivery import (
    append_tts_notice,
    deliver_voice_or_text,
    prepare_and_synthesize_tts,
)
from src.db.redis import get_redis_client
from src.db.repositories import ChatRepository, LLMRepository
from src.db.repositories import (
    chat_repo as default_chat_repo,
)
from src.db.repositories import (
    llm_repo as default_llm_repo,
)
from src.db.session import SessionFactory, async_session_factory
from src.i18n import resolve_chat_locale
from src.services.agent import agent_service
from src.services.agent_types import extract_partial_usage_records
from src.services.billing import LLMCallUsage
from src.services.global_config import get_global_config
from src.services.global_config_schema import normalize_chat_max_iterations
from src.services.ingestion import push_message_to_stream
from src.services.llm import LLMAuthError
from src.services.llm_config import LLMConfigError, ResolvedLLMConfig, resolve_chat_llm_config
from src.services.memory import memory_service
from src.services.persona import resolve_effective_system_prompt
from src.services.proactive.radar import ProactiveRadar
from src.services.proactive.scorer import proactive_scorer
from src.services.proactive.state import ProactiveStateManager
from src.services.tts.config import resolve_chat_tts_config
from src.services.tts.types import ResolvedTTSConfig
from src.services.user_memory.service import user_memory_service
from src.utils import format_duration
from src.utils.timezone import format_datetime_for_chat
from src.workers.lifecycle import StoppableWorkerMixin
from src.workers.proactive_prompts import (
    PreparedChatConfig,
    ProactiveGenerationPrompts,
    ProactiveTaskMeta,
    _find_ineligible_reason,
    build_chat_config_from_snapshot,
    build_proactive_generation_prompts,
    build_scorer_kwargs,
    build_working_memory_index,
    check_already_answered_in_db,
    find_snapshot_ineligible_reason,
    parse_task_meta,
    persist_proactive_usage,
    resolve_proactive_target,
)
from src.workers.proactive_stream import ProactiveStreamEvaluator

logger = logging.getLogger("chimey.proactive.worker")


def _build_proactive_media_meta(
    parsed: ProactiveTaskMeta,
    decision_label: str,
    reply_to_message_id: int | None,
) -> dict[str, Any]:
    """构造持久化到 `messages.media_meta` 的主动发言溯源标签（无需变更数据库表结构）。"""
    meta: dict[str, Any] = {
        "is_proactive": True,
        "proactive_track": parsed.track,
        "proactive_sub_type": parsed.sub_type,
        "proactive_decision": decision_label,
        "proactive_target_message_id": parsed.message_id,
    }
    if parsed.stage1_source:
        meta["proactive_trigger"] = parsed.stage1_source
    if parsed.stage1_prob is not None:
        meta["proactive_stage1_prob"] = round(parsed.stage1_prob, 4)
    if reply_to_message_id is not None:
        meta["proactive_reply_to_message_id"] = reply_to_message_id
    return meta


class ProactiveWorker(StoppableWorkerMixin):
    """AI 自助加入群聊讨论后台守护进程 (Stage 2 迟滞复检 + Stage 3 LLM决策 + Stage 4 执行与闭环)"""

    def __init__(
        self,
        bot: Bot | None = None,
        session_factory: SessionFactory = async_session_factory,
        redis_client: aioredis.Redis | None = None,
        bot_manager: BotManager | None = None,
        state_manager: ProactiveStateManager | None = None,
        radar: ProactiveRadar | None = None,
        chat_repo: ChatRepository = default_chat_repo,
        llm_repo: LLMRepository = default_llm_repo,
        poll_interval: float = 2.0,
        stream_evaluator: ProactiveStreamEvaluator | None = None,
    ):
        self.bot = bot
        self.bot_manager = bot_manager
        self.session_factory = session_factory
        resolved_redis = redis_client or get_redis_client()
        self.redis_client = resolved_redis
        self.state = state_manager or ProactiveStateManager(resolved_redis)
        self.radar = radar or ProactiveRadar(self.state)
        self.chat_repo = chat_repo
        self.llm_repo = llm_repo
        self.poll_interval = poll_interval
        self.stream_evaluator = stream_evaluator or ProactiveStreamEvaluator(
            redis_client=resolved_redis,
            session_factory=session_factory,
            state_manager=self.state,
            radar=self.radar,
        )
        self._init_lifecycle()

    def _resolve_sender_bot(self, task: dict[str, Any], chat_bot_id: int | None = None) -> Bot | None:
        """根据最新群组归属（优先）与任务快照解析负责发信的 Bot 实例。"""
        target_bot_id = chat_bot_id if chat_bot_id is not None else task.get("bot_id")
        if self.bot_manager:
            if target_bot_id is None and len(self.bot_manager.get_all_bots()) > 1:
                return None
            return self.bot_manager.get_bot(target_bot_id)
        return self.bot

    async def _set_generation_failure_backoff(self, chat_id: int, track: str) -> None:
        """主 LLM 生成失败后让该群该轨道静默一段时间，避免上游故障期每次触发都空烧打分+生成调用"""
        cooldown = get_global_config().proactive_generation_failure_cooldown_seconds
        await self.state.set_llm_failure_cooldown(
            chat_id=chat_id, track=track, cooldown_seconds=cooldown
        )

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
                self.llm_repo, self.session_factory, chat_id, user_id, message_id, scene, records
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
        """优先读取 Redis 缓存快照执行 Stage 2 门禁资格预检，减少不达标任务的 DB 查询。"""
        snap = await get_chat_proactive_config(
            self.redis_client,
            parsed.chat_id,
            session_factory=self.session_factory,
            chat_repo=self.chat_repo,
        )
        reason = find_snapshot_ineligible_reason(snap, parsed)
        if reason is not None:
            logger.info(
                "群组 %s 跳过主动交互任务 (message_id=%s): %s",
                parsed.chat_id,
                parsed.message_id,
                reason,
            )
            return None
        return build_chat_config_from_snapshot(snap, parsed)

    async def _load_execution_context(
        self, parsed: ProactiveTaskMeta, cfg: PreparedChatConfig, bot_id: int
    ) -> tuple[list[dict[str, str]], ResolvedLLMConfig, ResolvedTTSConfig | None] | None:
        """短只读事务：迟滞防抢复检、工作记忆构建、群资格二次复核、按群 LLM 与 TTS 配置解析。"""
        stale_reason: str | None = None
        async with self.session_factory() as session:
            if parsed.track == "utility" and await self._check_if_already_answered(
                session=session,
                chat_id=parsed.chat_id,
                target_message_id=parsed.message_id,
                trigger_user_id=parsed.user_id,
                trigger_dt=parsed.trigger_dt,
            ):
                return None
            chat_rec = await self.chat_repo.get_chat(session, parsed.chat_id)
            stale_reason = _find_ineligible_reason(chat_rec, parsed)
            if stale_reason is not None:
                logger.info(
                    "群组 %s DB 复核未通过，中止主动交互 (message_id=%s): %s",
                    parsed.chat_id,
                    parsed.message_id,
                    stale_reason,
                )
            else:
                recent_context = await memory_service.build_working_memory(
                    session=session,
                    chat_id=parsed.chat_id,
                    reply_to_message_id=parsed.reply_to_parent_id,
                    timezone_str=cfg.timezone_str,
                    bot_id=bot_id,
                    anchor_message_id=None if parsed.is_hot_velocity else parsed.message_id,
                )
                llm_cfg = await self._safe_resolve_llm_cfg(session, parsed.chat_id)
                if llm_cfg is None:
                    return None
                cfg.chat_title = chat_rec.title or cfg.chat_title
                cfg.custom_system_prompt = resolve_effective_system_prompt(chat_rec)
                cfg.agent_max_iterations = normalize_chat_max_iterations(
                    getattr(chat_rec, "agent_max_iterations", None)
                )
                raw_lang = getattr(chat_rec, "language", None)
                cfg.language = raw_lang.strip() if isinstance(raw_lang, str) and raw_lang.strip() else None
                tts_cfg = await resolve_chat_tts_config(session, parsed.chat_id, chat_record=chat_rec)
                cfg.user_memory_block, cfg.group_memory_block = (
                    await user_memory_service.load_proactive_memory_blocks_in_session(
                        session,
                        chat_record=chat_rec,
                        chat_id=parsed.chat_id,
                        target_user_id=parsed.user_id,
                        target_speaker=parsed.speaker,
                        timezone_str=cfg.timezone_str,
                    )
                )
                return recent_context, llm_cfg, tts_cfg
        if stale_reason is not None:
            await invalidate_chat_proactive_config(self.redis_client, parsed.chat_id)
        return None

    async def _safe_resolve_llm_cfg(
        self, session: AsyncSession, chat_id: int
    ) -> ResolvedLLMConfig | None:
        """在读事务内安全解析按群 LLM 配置。"""
        try:
            return await resolve_chat_llm_config(session, chat_id, self.chat_repo)
        except LLMConfigError as exc:
            logger.warning("群组 %s 主动交互跳过（LLM 配置损坏）：%s", chat_id, exc)
            return None

    async def _evaluate_candidate(
        self,
        parsed: ProactiveTaskMeta,
        cfg: PreparedChatConfig,
        recent_context_msgs: list[dict[str, str]],
        llm_cfg: ResolvedLLMConfig,
    ) -> Any | None:
        """Stage 3 打分评估（无 DB 事务），并独立落账打分消耗与拒绝退避。"""
        now_local = format_datetime_for_chat(datetime.now(UTC), cfg.timezone_str)
        decision = await proactive_scorer.evaluate(
            **build_scorer_kwargs(parsed, cfg, recent_context_msgs, now_local),
            llm_config=llm_cfg.effective_scorer,
        )
        s_usage = getattr(decision, "usage", None)
        if isinstance(s_usage, LLMCallUsage):
            await self._log_proactive_usage(
                parsed.chat_id, parsed.user_id, parsed.message_id, "proactive_scorer", [s_usage]
            )
        stage1_src = parsed.stage1_source or "unknown"
        stage1_prob = f"{parsed.stage1_prob:.3f}" if parsed.stage1_prob is not None else "n/a"
        track_matched = decision.decision.strip().lower() == parsed.track.strip().lower()
        if decision.should_intervene and track_matched:
            logger.info(
                "🎯 群组 %s 主动交互决策通过: %s (置信度: %.2f, Stage1来源: %s, p1=%s, 原因: %s) message_id=%s",
                parsed.chat_id,
                decision.decision,
                decision.confidence,
                stage1_src,
                stage1_prob,
                decision.reason,
                parsed.message_id,
            )
            return decision
        if decision.should_intervene and not track_matched:
            logger.info(
                "群组 %s 主动交互跨轨决策被拦截: 触发轨道=%s, 打分返回=%s (置信度: %.2f, Stage1来源: %s, p1=%s, 原因: %s) message_id=%s",
                parsed.chat_id,
                parsed.track,
                decision.decision,
                decision.confidence,
                stage1_src,
                stage1_prob,
                decision.reason,
                parsed.message_id,
            )
        else:
            logger.info(
                "群组 %s 主动交互决策未达介入阈值: %s (置信度: %.2f, Stage1来源: %s, p1=%s, 原因: %s) message_id=%s",
                parsed.chat_id,
                decision.decision,
                decision.confidence,
                stage1_src,
                stage1_prob,
                decision.reason,
                parsed.message_id,
            )
        rejection_cd = get_global_config().proactive_rejection_cooldown_seconds
        await self.state.set_rejection_cooldown(chat_id=parsed.chat_id, track=parsed.track, cooldown_seconds=rejection_cd)
        return None

    async def _handle_generation_error(
        self, exc: Exception, parsed: ProactiveTaskMeta, decision_type: str
    ) -> None:
        """异常中断时补记已产生的部分用量并设置轨道退避。"""
        partial = extract_partial_usage_records(exc)
        if partial:
            await self._log_proactive_usage(parsed.chat_id, parsed.user_id, parsed.message_id, "proactive_chat", partial)
        if isinstance(exc, LLMAuthError):
            logger.warning("群组 %s %s主动交互跳过（LLM 配置异常）：%s", parsed.chat_id, decision_type, exc)
        else:
            logger.warning("群组 %s %s Agent 生成异常，跳过本轮并退避：%s", parsed.chat_id, decision_type, exc, exc_info=True)
        await self._set_generation_failure_backoff(parsed.chat_id, parsed.track)

    async def _generate_reply(
        self,
        parsed: ProactiveTaskMeta,
        cfg: PreparedChatConfig,
        recent_context_msgs: list[dict[str, str]],
        llm_cfg: ResolvedLLMConfig,
        bot_name: str,
        prompts: ProactiveGenerationPrompts,
        decision_type: str,
        tts_cfg: ResolvedTTSConfig | None = None,
    ) -> str | None:
        """Stage 4 生成回复（透传 session_factory，工具按需短连接）。"""
        start_t = time.perf_counter()
        try:
            chat_kwargs: dict[str, Any] = {
                "session_factory": self.session_factory,
                "chat_id": parsed.chat_id,
                "chat_title": cfg.chat_title,
                "timezone_str": cfg.timezone_str,
                "user_query": prompts.user_prompt,
                "recent_context": recent_context_msgs,
                "llm_config": llm_cfg,
                "custom_system_prompt": prompts.custom_system_prompt,
                "quoted_message_info": None,
                "bot_name": bot_name,
            }
            if tts_cfg is not None:
                chat_kwargs["tts_config"] = tts_cfg
            if prompts.scene_instruction:
                chat_kwargs["scene_instruction"] = prompts.scene_instruction
            if cfg.agent_max_iterations is not None:
                chat_kwargs["max_iterations"] = cfg.agent_max_iterations
            chat_kwargs["chat_language"] = resolve_chat_locale(cfg.language)
            if cfg.group_memory_block:
                chat_kwargs["group_memory_block"] = cfg.group_memory_block
            if cfg.user_memory_block:
                chat_kwargs["user_memory_block"] = cfg.user_memory_block
            reply_content = await agent_service.chat(**chat_kwargs)
        except Exception as exc:
            await self._handle_generation_error(exc, parsed, decision_type)
            return None
        logger.info(
            "群组 %s %s Agent 回复生成完成 (耗时: %s, message_id=%s)",
            parsed.chat_id, decision_type, format_duration(time.perf_counter() - start_t), parsed.message_id,
        )
        return reply_content

    async def _enrich_context_for_target(
        self,
        parsed: ProactiveTaskMeta,
        cfg: PreparedChatConfig,
        bot_id: int | None,
        recent_context_msgs: list[dict[str, str]],
        reply_to_message_id: int | None,
        parent_message_id: int | None,
        context_index: dict[int, Any],
    ) -> list[dict[str, str]]:
        """若最终选定的目标消息引用了窗口外父消息，补拉其引用链与前后文。"""
        if reply_to_message_id is None or parent_message_id is None:
            return recent_context_msgs
        if parent_message_id in context_index:
            return recent_context_msgs
        async with self.session_factory() as session:
            enriched = await memory_service.build_working_memory(
                session=session,
                chat_id=parsed.chat_id,
                reply_to_message_id=parent_message_id,
                timezone_str=cfg.timezone_str,
                bot_id=bot_id,
                anchor_message_id=reply_to_message_id,
            )
        return enriched or recent_context_msgs

    async def _deliver_proactive_reply(
        self,
        sender_bot: Bot,
        parsed: ProactiveTaskMeta,
        cfg: PreparedChatConfig,
        reply_content: str,
        decision_label: str,
        reply_to_message_id: int | None,
        tts_cfg: ResolvedTTSConfig | None = None,
    ) -> bool:
        """按需合成语音、解析跳转链接、发往 Telegram、先占成功介入冷却、再回推 Stream。"""
        delivery = await prepare_and_synthesize_tts(
            bot=sender_bot,
            action_chat_id=parsed.chat_id,
            raw_reply=str(reply_content),
            tts_config=tts_cfg,
            scene="proactive_tts",
            source_chat_id=parsed.chat_id,
            locale=resolve_chat_locale(cfg.language),
        )
        if delivery.usage is not None:
            await self._log_proactive_usage(
                parsed.chat_id, parsed.user_id, parsed.message_id, "proactive_tts", [delivery.usage]
            )
        resolved_text = resolve_telegram_message_links(
            text=delivery.clean_text, chat_id=parsed.chat_id, chat_username=None
        )
        display_text = append_tts_notice(resolved_text, delivery.notice)
        sent_messages = await deliver_voice_or_text(
            bot=sender_bot,
            chat_id=parsed.chat_id,
            display_text=display_text,
            delivery=delivery,
            reply_to_message_id=reply_to_message_id,
            parse_mode="HTML",
            fallback_sender=safe_send_message,
        )
        if not sent_messages:
            return False
        # 发送成功即先占冷却：回推 Stream 失败也不应导致冷却缺失而重复介入。
        await self.state.set_intervention_cooldown(
            chat_id=parsed.chat_id, track=parsed.track, cooldown_seconds=cfg.cooldown_sec, timezone_str=cfg.timezone_str
        )
        proactive_meta = _build_proactive_media_meta(parsed, decision_label, reply_to_message_id)
        source_chunks = split_message_text(resolved_text)
        for idx, s_msg in enumerate(sent_messages[: len(source_chunks)]):
            try:
                await push_message_to_stream(
                    redis_client=self.redis_client,
                    message=s_msg,
                    is_self=True,
                    reply_to_message_id=reply_to_message_id if idx == 0 else None,
                    text_override=source_chunks[idx],
                    bot_id=sender_bot.id,
                    media_meta_extra=proactive_meta,
                )
            except Exception as exc:
                # 回推失败仅记日志：消息已发出、冷却已占，不再让异常上抛导致任务半残
                # （该回复将缺失入库，接受此降级；用量此前已在 _execute_and_send 落账）。
                logger.warning(
                    "群组 %s 主动回复回推 Redis Stream 失败 (message_id=%s): %s",
                    parsed.chat_id, getattr(s_msg, "message_id", None), exc,
                )
        logger.info("✅ 群组 %s 成功完成主动介入 (%s), 回复目标消息 %s, 发出 Bot 消息: %s", parsed.chat_id, decision_label, reply_to_message_id, [m.message_id for m in sent_messages])
        return True

    async def process_task(self, task: dict[str, Any]) -> bool:
        """处理单条唤醒的主动交互任务（各阶段短事务与外部 I/O 严格解耦）"""
        parsed = parse_task_meta(task)
        if parsed.track == "utility":
            await self.state.clear_utility_pending(parsed.chat_id)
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
            logger.warning(
                "No sender bot available for chat_id %s (chat_bot_id=%s, task_bot_id=%s), skip proactive task.",
                parsed.chat_id,
                cfg.chat_bot_id,
                task.get("bot_id"),
            )
            return False
        bot_info = await sender_bot.me()
        loaded = await self._load_execution_context(parsed, cfg, bot_info.id)
        if loaded is None:
            return False
        recent_context_msgs, llm_cfg, tts_cfg = loaded
        decision = await self._evaluate_candidate(parsed, cfg, recent_context_msgs, llm_cfg)
        if decision is None:
            return False
        return await self._execute_and_send(
            sender_bot,
            bot_info.full_name or bot_info.username or "Chimey",
            parsed,
            cfg,
            recent_context_msgs,
            llm_cfg,
            decision,
            bot_id=bot_info.id,
            tts_cfg=tts_cfg,
        )

    async def _execute_and_send(
        self,
        sender_bot: Bot,
        bot_name: str,
        parsed: ProactiveTaskMeta,
        cfg: PreparedChatConfig,
        recent_context_msgs: list[dict[str, str]],
        llm_cfg: ResolvedLLMConfig,
        decision: Any,
        bot_id: int | None = None,
        tts_cfg: ResolvedTTSConfig | None = None,
    ) -> bool:
        """解析回复目标、构造强锚定提示词、调用 Agent、落账并发送主动回复。"""
        context_index = build_working_memory_index(recent_context_msgs)
        resolution = resolve_proactive_target(parsed, decision, context_index)
        effective_context_msgs = await self._enrich_context_for_target(
            parsed,
            cfg,
            bot_id,
            recent_context_msgs,
            resolution.reply_to_message_id,
            resolution.parent_message_id,
            context_index,
        )
        effective_index = (
            context_index
            if effective_context_msgs is recent_context_msgs
            else build_working_memory_index(effective_context_msgs)
        )
        parent_item = (
            effective_index.get(resolution.parent_message_id)
            if resolution.parent_message_id is not None
            else None
        )
        prompts = build_proactive_generation_prompts(
            decision.decision,
            cfg.custom_system_prompt,
            resolution.target_speaker,
            resolution.target_text,
            parsed.sub_type,
            resolution.reply_to_message_id,
            decision_reason=getattr(decision, "reason", None),
            parent_id=parent_item.message_id if parent_item is not None else None,
            parent_speaker=parent_item.speaker if parent_item is not None else None,
            parent_text=parent_item.text if parent_item is not None else None,
            parent_is_bot=parent_item.is_bot if parent_item is not None else False,
            parent_is_self=parent_item.is_self if parent_item is not None else False,
        )
        if prompts is None:
            return False
        reply_content = await self._generate_reply(
            parsed,
            cfg,
            effective_context_msgs,
            llm_cfg,
            bot_name,
            prompts,
            decision.decision,
            tts_cfg=tts_cfg,
        )
        if not reply_content:
            logger.info("群组 %s Agent 生成内容为空，放弃主动交互 (message_id=%s)", parsed.chat_id, parsed.message_id)
            return False
        chat_records = list(getattr(reply_content, "usage_records", None) or [])
        if chat_records:
            await self._log_proactive_usage(parsed.chat_id, parsed.user_id, parsed.message_id, "proactive_chat", chat_records)
        return await self._deliver_proactive_reply(
            sender_bot,
            parsed,
            cfg,
            reply_content,
            decision.decision,
            resolution.reply_to_message_id,
            tts_cfg=tts_cfg,
        )

    async def run_once(self) -> int:
        """单次拉取并处理已到期的延迟任务（每次任务内部按需申请短生命周期连接）"""
        tasks = await self.state.pop_due_tasks(limit=5)
        if not tasks:
            return 0
        handled_count = 0
        for task in tasks:
            if not self.running:
                break
            logger.info("处理主动交互任务: %s", task.get("task_id"))
            try:
                if await self.process_task(task):
                    handled_count += 1
            except Exception as e:
                logger.error("处理主动交互任务异常 (%s): %s", task.get("task_id"), e)
        return handled_count

    async def _run_delayed_loop(self) -> None:
        """Stage 2~4 延迟任务轮询循环。"""
        logger.info("ProactiveWorker 延迟任务循环已启动，轮询间隔 %.1fs", self.poll_interval)
        try:
            while self.running:
                try:
                    await self.run_once()
                except Exception as e:
                    logger.error("ProactiveWorker 延迟轮询异常: %s", e)
                if await self._wait_or_stop(self.poll_interval):
                    break
        except asyncio.CancelledError:
            pass

    async def _run_stream_loop(self) -> None:
        """Stage 0+1 独立消费组消息评估循环（建组与 PEL 重捞均在重试保护内）。"""
        group_ready = False
        try:
            while self.running:
                try:
                    if not group_ready:
                        await self.stream_evaluator.setup_group()
                        recovered = await self.stream_evaluator.drain_pending()
                        group_ready = True
                        logger.info(
                            "ProactiveWorker Stream 消费循环已启动 (group=%s, pending_recovered=%d)",
                            self.stream_evaluator.group_name,
                            recovered,
                        )
                    await self.stream_evaluator.consume_once()
                except Exception as e:
                    logger.error("ProactiveWorker Stream 评估异常: %s", e)
                    if await self._wait_or_stop(1.0):
                        break
        except asyncio.CancelledError:
            pass

    async def start(self) -> None:
        """并发运行 Stage 0+1 流式评估与 Stage 2~4 延迟决策循环。"""
        await asyncio.gather(
            self._run_delayed_loop(),
            self._run_stream_loop(),
        )

    def stop(self) -> None:
        super().stop()
        self.stream_evaluator.stop()
