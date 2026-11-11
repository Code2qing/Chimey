import asyncio
import logging
import time
from datetime import UTC, datetime
from typing import Any

import litellm
import redis.asyncio as aioredis
from aiogram import Bot
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.bot.manager import BotManager
from src.bot.utils.sender import (
    resolve_telegram_message_links,
    safe_send_message,
    split_message_text,
)
from src.config import settings
from src.db.models import Message
from src.db.repositories import (
    ChatRepository,
    LLMRepository,
    MessageRepository,
)
from src.db.repositories import (
    chat_repo as default_chat_repo,
)
from src.db.repositories import (
    llm_repo as default_llm_repo,
)
from src.db.repositories import (
    message_repo as default_message_repo,
)
from src.services.agent import AgentService
from src.services.billing import LLMCallUsage
from src.services.ingestion import push_message_to_stream
from src.services.llm_config import (
    LLMConfigError,
    ResolvedLLMConfig,
    resolve_chat_llm_config,
)
from src.services.memory import MemoryService
from src.services.proactive.radar import ProactiveRadar
from src.services.proactive.scorer import ProactiveScorer
from src.services.proactive.state import ProactiveStateManager, is_in_quiet_hours
from src.utils import format_duration
from src.utils.timezone import format_datetime_for_chat

logger = logging.getLogger("memoflow.proactive.worker")


class ProactiveWorker:
    """AI 自助加入群聊讨论后台守护进程 (Stage 2 迟滞复检 + Stage 3 LLM决策 + Stage 4 执行与闭环)"""

    def __init__(
        self,
        bot: Bot | None = None,
        session_factory: async_sessionmaker | None = None,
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
        self.redis_client = redis_client
        self.state = state_manager or ProactiveStateManager(redis_client)
        self.radar = radar or ProactiveRadar(self.state)
        self._custom_scorer = scorer is not None
        self._custom_agent = agent_service is not None
        self.scorer = scorer or ProactiveScorer()
        self.agent_service = agent_service or AgentService()
        self.memory_service = memory_service or MemoryService()
        self.chat_repo = chat_repo or default_chat_repo
        self.message_repo = message_repo or default_message_repo
        self.llm_repo = llm_repo or default_llm_repo
        self.poll_interval = poll_interval
        self.running = True

    def _resolve_sender_bot(
        self, task: dict[str, Any], chat_bot_id: int | None = None
    ) -> Bot | None:
        """根据任务 Payload 与群组归属动态解析负责发信的 Bot 客户端实例"""
        target_bot_id = task.get("bot_id") or chat_bot_id
        if self.bot_manager:
            return self.bot_manager.get_bot(target_bot_id)
        return self.bot

    async def _set_generation_failure_backoff(self, chat_id: int, track: str) -> None:
        """主 LLM 生成失败后让该群该轨道静默一段时间，避免上游故障期每次触发都空烧打分+生成调用"""
        cooldown = getattr(settings, "PROACTIVE_GENERATION_FAILURE_COOLDOWN_SECONDS", 300)
        await self.state.set_llm_failure_cooldown(
            chat_id=chat_id,
            track=track,
            cooldown_seconds=cooldown,
        )

    def _agent_service_for_cfg(self, cfg: ResolvedLLMConfig | None) -> AgentService:
        """按已解析的群 LLM 配置返回 AgentService。"""
        base = self.agent_service
        if cfg is None or (self._custom_agent and not cfg.is_custom):
            return base
        return AgentService(
            model=cfg.model,
            api_key=cfg.api_key,
            api_base=cfg.api_base,
            max_iterations=base.max_iterations,
            reasoning_effort=cfg.reasoning_effort,
            search_service=base.search_service,
            enable_web_search=base.enable_web_search,
            web_search_service=base.web_search_service,
            vision_service=cfg.vision.service if cfg.vision else base.vision_service,
            vision_mode=cfg.vision.mode if cfg.vision else None,
            supports_vision=cfg.supports_vision,
            pricing=cfg.pricing,
        )

    def _scorer_for_cfg(self, cfg: ResolvedLLMConfig | None) -> ProactiveScorer:
        """按已解析的群 LLM 配置返回打分器"""
        if cfg is None or (self._custom_scorer and not cfg.scorer.is_custom):
            return self.scorer
        s = cfg.scorer
        return ProactiveScorer(
            model=s.model,
            api_base=s.api_base,
            api_key=s.api_key,
            reasoning_effort=s.reasoning_effort,
            pricing=s.pricing,
        )

    async def _log_proactive_usage(
        self,
        session: AsyncSession,
        chat_id: int,
        user_id: int | None,
        message_id: int | None,
        scene: str,
        records: list[LLMCallUsage],
    ) -> None:
        """将主动讨论产生的 Token 消耗写入数据库账本（counts_toward_quota=False，不扣减群友每日额度）"""
        if not records:
            return
        try:
            for rec in records:
                await self.llm_repo.record_usage(
                    session=session,
                    chat_id=chat_id,
                    user_id=user_id,
                    message_id=message_id,
                    scene=scene,
                    counts_toward_quota=False,
                    provider_name=rec.provider_name,
                    model_key=rec.model_key,
                    prompt_tokens=rec.prompt_tokens,
                    cached_tokens=rec.cached_tokens,
                    completion_tokens=rec.completion_tokens,
                    credits_cost=rec.credits_cost,
                )
            await session.commit()
        except Exception as exc:
            logger.warning("记录主动交互 Token 流水失败 (chat=%s): %s", chat_id, exc)
            try:
                await session.rollback()
            except Exception:
                pass

    async def _check_if_already_answered(
        self,
        session: AsyncSession,
        chat_id: int,
        target_message_id: int,
        trigger_user_id: int,
        trigger_dt: datetime,
    ) -> bool:
        """Stage 2: 迟滞防抢环境复检。若在等待期间真人已回复该提问，或提问者已表示搞定，则返回 True"""
        # 1. 检查是否有真人回复该提问 (严格位于原提问之后)
        stmt = select(Message).where(
            Message.chat_id == chat_id,
            Message.reply_to_message_id == target_message_id,
            Message.message_id > target_message_id,
            Message.is_bot.is_(False),
            Message.is_self.is_(False),
        )
        reply_res = await session.execute(stmt)
        if reply_res.scalars().first():
            logger.info("群组 %s 消息 %s 已被真人回复，取消主动介入", chat_id, target_message_id)
            return True

        # 2. 检查提问者本人后续是否发言表示问题已解决 (严格限制 message_id > target_message_id 排除原提问自身)
        followup_stmt = (
            select(Message.text)
            .where(
                Message.chat_id == chat_id,
                Message.user_id == trigger_user_id,
                Message.message_id > target_message_id,
            )
            .limit(100)
        )
        followup_res = await session.execute(followup_stmt)
        solved_keywords = ("解决了", "搞定了", "弄好了", "没事了", "懂了", "好了好了", "谢谢大家")
        for (f_text,) in followup_res.all():
            if any(kw in f_text for kw in solved_keywords):
                logger.info("群组 %s 提问者已解决问题，取消主动介入", chat_id)
                return True

        return False

    async def process_task(self, session: AsyncSession, task: dict[str, Any]) -> bool:
        """处理单条唤醒的主动交互任务"""
        chat_id = int(task["chat_id"])
        message_id = int(task["message_id"])
        user_id = int(task.get("user_id", 0))
        speaker = task.get("speaker", "群友")
        text = task.get("text", "")
        track = task.get("track", "utility")
        sub_type = task.get("sub_type", "question")
        trigger_ts = float(task.get("trigger_time", 0.0))
        trigger_dt = datetime.fromtimestamp(trigger_ts, tz=UTC)

        # 1. 查询群组配置
        chat = await self.chat_repo.get_chat(session, chat_id)
        if not chat:
            logger.info("群组 %s 记录不存在，跳过主动交互任务 (message_id=%s)", chat_id, message_id)
            return False
        if not chat.is_active:
            logger.info(
                "群组 %s 未激活 (is_active=False)，跳过主动交互任务 (message_id=%s)",
                chat_id,
                message_id,
            )
            return False
        if not chat.proactive_enabled:
            logger.info(
                "群组 %s 未开启主动讨论 (proactive_enabled=False)，跳过任务 (message_id=%s)",
                chat_id,
                message_id,
            )
            return False

        # 检查群工作模式过滤
        if chat.proactive_mode == "utility_only" and track != "utility":
            logger.info(
                "群组 %s 处于 utility_only 模式，跳过 %s 任务 (message_id=%s)",
                chat_id,
                track,
                message_id,
            )
            return False
        if chat.proactive_mode == "banter_only" and track != "banter":
            logger.info(
                "群组 %s 处于 banter_only 模式，跳过 %s 任务 (message_id=%s)",
                chat_id,
                track,
                message_id,
            )
            return False

        # 检查免打扰静默时段
        if is_in_quiet_hours(chat.proactive_quiet_hours, chat.timezone):
            logger.info(
                "群组 %s 处于免打扰静默时段 (%s, %s)，跳过主动交互 (message_id=%s)",
                chat_id,
                chat.proactive_quiet_hours,
                chat.timezone,
                message_id,
            )
            return False

        # 检查冷却与频控门禁（优先使用当前群独立配置，fallback 到全局默认）
        cooldown_sec = (
            chat.proactive_cooldown_utility
            if track == "utility"
            else chat.proactive_cooldown_banter
        )
        min_msg_gap = (
            chat.proactive_min_message_gap
            if getattr(chat, "proactive_min_message_gap", None) is not None
            else settings.PROACTIVE_DEFAULT_MIN_MESSAGE_GAP
        )
        max_daily_banter = (
            chat.proactive_max_daily_banter
            if getattr(chat, "proactive_max_daily_banter", None) is not None
            else settings.PROACTIVE_DEFAULT_MAX_DAILY_BANTER
        )

        allowed = await self.state.check_cooldown_and_gate(
            chat_id=chat_id,
            track=track,
            cooldown_seconds=cooldown_sec,
            min_message_gap=min_msg_gap,
            max_daily_banter=max_daily_banter,
            timezone_str=chat.timezone,
        )
        if not allowed:
            logger.info("群组 %s 轨道 %s 未通过冷却/频控门禁", chat_id, track)
            return False

        # 2. Stage 2 迟滞防抢环境复检（尤其是 utility 轨道）
        if track == "utility":
            already_answered = await self._check_if_already_answered(
                session=session,
                chat_id=chat_id,
                target_message_id=message_id,
                trigger_user_id=user_id,
                trigger_dt=trigger_dt,
            )
            if already_answered:
                return False

        # 3. 组装上下文与 Stage 3 Fast LLM 决策
        sender_bot = self._resolve_sender_bot(task, getattr(chat, "bot_id", None))
        if not sender_bot:
            logger.warning("No sender bot available for chat_id %s, skip proactive task.", chat_id)
            return False
        bot_info = await sender_bot.get_me()
        # 传递触发消息自身回复的父级消息 ID 进行工作记忆向上溯源；绝不生硬截断，完整保留上下文
        reply_to_parent_id = task.get("reply_to_parent_id")
        raw_context_msgs = await self.memory_service.build_working_memory(
            session=session,
            chat_id=chat_id,
            reply_to_message_id=reply_to_parent_id,
            timezone_str=chat.timezone,
            bot_id=bot_info.id,
        )

        context_lines = [m["content"] for m in raw_context_msgs]
        recent_context_str = "\n".join(context_lines)

        is_hot_velocity = track == "banter" and sub_type == "hot_velocity"
        now_local = format_datetime_for_chat(datetime.now(UTC), chat.timezone)
        # 按群解析 LLM 配置（含打分模型）；配置损坏则跳过本轮任务（不打扰群聊）
        llm_cfg = None
        try:
            llm_cfg = await resolve_chat_llm_config(session, chat_id, self.chat_repo)
        except LLMConfigError as exc:
            if not (self._custom_scorer and self._custom_agent) or "非法类型" not in str(exc):
                logger.warning("群组 %s 主动交互跳过（LLM 配置损坏）：%s", chat_id, exc)
                return False
        decision = await self._scorer_for_cfg(llm_cfg).evaluate(
            chat_title=chat.title,
            timezone_str=chat.timezone,
            current_time_str=now_local,
            recent_context=recent_context_str,
            candidate_track=track,
            sub_type=sub_type,
            target_speaker=None if is_hot_velocity else speaker,
            target_text=None if is_hot_velocity else text,
            target_message_id=None if is_hot_velocity else message_id,
        )
        s_usage = getattr(decision, "usage", None)
        if isinstance(s_usage, LLMCallUsage):
            await self._log_proactive_usage(
                session, chat_id, user_id, message_id, "proactive_scorer", [s_usage]
            )

        if not decision.should_intervene:
            logger.info(
                "群组 %s 主动交互决策未达到介入阈值: %s (置信度: %.2f, 原因: %s) message_id=%s",
                chat_id,
                decision.decision,
                decision.confidence,
                decision.reason,
                message_id,
            )
            # 决策未通过时设置被拒退避冷静期，避免热聊时不适合介入时频繁空转唤醒 LLM
            rejection_cooldown = getattr(
                settings,
                "PROACTIVE_REJECTION_COOLDOWN_SECONDS",
                300,
            )
            await self.state.set_rejection_cooldown(
                chat_id=chat_id,
                track=track,
                cooldown_seconds=rejection_cooldown,
            )
            return False

        logger.info(
            "🎯 群组 %s 主动交互决策通过: %s (置信度: %.2f, 原因: %s) message_id=%s, 开始调用 Agent 生成回复",
            chat_id,
            decision.decision,
            decision.confidence,
            decision.reason,
            message_id,
        )

        # 4. Stage 4 执行生成与消息发送
        if track == "banter" and sub_type == "hot_velocity":
            target_reply_id = decision.reply_to_message_id
        else:
            target_reply_id = message_id

        if decision.decision == "UTILITY":
            # 实用模式：调用 AgentService 进行解答与历史检索
            # 注意：此处是 Bot 主动发起对群友讨论的解答，并非群友回复了谁在提问，因此 target_reply_info 传 None
            user_prompt = f"请针对群友【{speaker}】的提问或讨论简明扼要地解答：{text}"
            start_t = time.perf_counter()
            try:
                agent_svc = self._agent_service_for_cfg(llm_cfg)
                reply_content = await agent_svc.chat(
                    session=session,
                    chat_id=chat_id,
                    chat_title=chat.title,
                    timezone_str=chat.timezone,
                    user_query=user_prompt,
                    recent_context=raw_context_msgs,
                    custom_system_prompt=chat.system_prompt,
                    target_reply_info=None,
                    bot_name=bot_info.full_name or "Memoflow",
                )
            except litellm.AuthenticationError as exc:
                # 按群配置损坏/key 失效：不回退全局，直接跳过本轮主动任务；同时设置失败退避，避免坏配置下每次触发都空烧
                logger.warning("群组 %s 实用模式主动交互跳过（LLM 配置异常）：%s", chat_id, exc)
                await self._set_generation_failure_backoff(chat_id, track)
                return False
            except Exception as exc:
                # 主 LLM 生成异常（限流/超时/上游故障等）：跳过本轮并设置失败退避，避免故障期每次触发都空烧打分+生成调用
                # 带 exc_info 记录堆栈：编程错误也会落到这里，不能只剩一行异常字符串无从定位
                logger.warning(
                    "群组 %s 实用模式 Agent 生成异常，跳过本轮并退避：%s",
                    chat_id,
                    exc,
                    exc_info=True,
                )
                await self._set_generation_failure_backoff(chat_id, track)
                return False
            elapsed = time.perf_counter() - start_t
            preview = (reply_content[:60] + "...") if len(reply_content) > 60 else reply_content
            logger.info(
                "群组 %s 实用模式 Agent 回复生成完成 (耗时: %s, message_id=%s): %s",
                chat_id,
                format_duration(elapsed),
                message_id,
                preview,
            )
            # 添加客气的路过缓冲词前缀（若尚未带有前缀）
            if not any(reply_content.startswith(p) for p in ("路过", "看大家", "冒个泡", "翻了下")):
                reply_content = f"路过补充一下：\n{reply_content}"
        elif decision.decision == "BANTER":
            # 幽默模式：通过 custom_system_prompt 叠加幽默准则，充分赋能 Agent 调用记忆/检索/统计工具
            base_prompt = chat.system_prompt or ""
            banter_system_prompt = (
                f"{base_prompt}\n\n"
                "【当前场景特殊指令 - 高情商机智搭子模式】\n"
                "你现在正在以群内“高情商机智搭子与气氛组”的身份主动参与讨论。\n"
                "1. 核心目标：发表一句风趣幽默、分寸感极佳的趣味发言或根据场景直接参与复读（One-Liner，必须控制在 30~50 字以内，发完即走，轻松自然，绝不长篇大论）；\n"
                "2. 分寸与情商守则（极重要）：\n"
                "   - 善意幽默：调侃要像熟络朋友间会心一笑的逗趣，温和风趣，切忌尖酸刻薄、冷嘲热讽或阴阳怪气；\n"
                "   - 给足台阶：即使发现群友言行矛盾或立Flag，应以轻度打趣、巧妙提醒或捧哏为主，严禁居高临下“公开处刑”让人难堪；\n"
                "   - 拒绝刻薄与攻击：严禁人身攻击、粗口谩骂，严禁杠精挑刺，严禁无营养的附和（如‘哈哈确实’、‘+1’）；\n"
                "3. 工具赋能：你可以根据需要自主调用所有群记忆、检索与统计工具寻找趣味素材（如立誓名场面、历史言论趣味对照）；如果你认为当前上下文已经足够精彩，也可以直接针对现场气氛即兴接梗，无需调用工具。"
            ).strip()

            if sub_type in ("flag", "assertion"):
                user_prompt = (
                    f'【系统触发】群友【{speaker}】刚刚发言："{text}"。\n'
                    "请自主评估是否需要调用工具查阅该群友的历史记录或立誓线索作为趣味素材，最后输出一句 30~50 字以内、分寸感极好、善意风趣的高情商调侃。"
                )
            elif sub_type == "hot_velocity":
                if target_reply_id:
                    user_prompt = (
                        f"【系统触发】群内多位群友正在高频热烈交流，决策评估决定回复消息 [message_id: {target_reply_id}]。\n"
                        "请结合当前群聊气氛与整体上下文，自主决定是否检索记忆，插一句 30~50 字以内、幽默风趣且高情商的机智接梗/善意调侃。"
                    )
                else:
                    user_prompt = (
                        "【系统触发】群内多位群友正在高频热烈交流，决策评估决定直接在群内发言（不回复特定单条消息）。\n"
                        "请结合当前群聊气氛与整体上下文，自主决定是否检索记忆，直接插一句 30~50 字以内、幽默风趣且高情商的机智接梗/气氛总结。"
                    )
            else:
                # 其他通用群聊热烈交流
                user_prompt = (
                    f'【系统触发】群内多位群友正在高频热烈交流（触发发言来自【{speaker}】："{text}"）。\n'
                    "请结合当前群聊气氛与话题，自主决定是否检索记忆，直接插一句 30~50 字以内、幽默风趣且高情商的机智接梗/气氛总结。"
                )

            start_t = time.perf_counter()
            try:
                agent_svc = self._agent_service_for_cfg(llm_cfg)
                reply_content = await agent_svc.chat(
                    session=session,
                    chat_id=chat_id,
                    chat_title=chat.title,
                    timezone_str=chat.timezone,
                    user_query=user_prompt,
                    recent_context=raw_context_msgs,
                    custom_system_prompt=banter_system_prompt,
                    target_reply_info=None,
                    bot_name=bot_info.full_name or "Memoflow",
                )
            except litellm.AuthenticationError as exc:
                # 按群配置损坏/key 失效：不回退全局，直接跳过本轮主动任务；同时设置失败退避，避免坏配置下每次触发都空烧
                logger.warning("群组 %s 幽默模式主动交互跳过（LLM 配置异常）：%s", chat_id, exc)
                await self._set_generation_failure_backoff(chat_id, track)
                return False
            except Exception as exc:
                # 主 LLM 生成异常（限流/超时/上游故障等）：跳过本轮并设置失败退避，避免故障期每次触发都空烧打分+生成调用
                # 带 exc_info 记录堆栈：编程错误也会落到这里，不能只剩一行异常字符串无从定位
                logger.warning(
                    "群组 %s 幽默模式 Agent 生成异常，跳过本轮并退避：%s",
                    chat_id,
                    exc,
                    exc_info=True,
                )
                await self._set_generation_failure_backoff(chat_id, track)
                return False
            elapsed = time.perf_counter() - start_t
            preview = (reply_content[:60] + "...") if len(reply_content) > 60 else reply_content
            logger.info(
                "群组 %s 幽默模式 Agent 回复生成完成 (耗时: %s, message_id=%s): %s",
                chat_id,
                format_duration(elapsed),
                message_id,
                preview,
            )
        else:
            return False

        if not reply_content:
            logger.info(
                "群组 %s Agent 生成内容为空，放弃主动交互 (message_id=%s)", chat_id, message_id
            )
            return False

        chat_records = list(getattr(reply_content, "usage_records", None) or [])
        if chat_records:
            await self._log_proactive_usage(
                session, chat_id, user_id, message_id, "proactive_chat", chat_records
            )

        # 解析消息跳转链接
        reply_content = resolve_telegram_message_links(
            text=reply_content,
            chat_id=chat_id,
            chat_username=None,
        )

        # 安全发送
        sent_messages = await safe_send_message(
            bot=sender_bot,
            chat_id=chat_id,
            text=reply_content,
            reply_to_message_id=target_reply_id,
            parse_mode="HTML",
        )

        if sent_messages:
            sent_msg_ids = [m.message_id for m in sent_messages]
            # 推入 Redis Stream 形成历史与引用链闭环；
            # 存入文本与问答链路统一用发送前原文按段切分（reply_content 无尾巴，分段与发送段一一对应），
            # 不存 Telegram 渲染后的纯文本
            source_chunks = split_message_text(reply_content)
            for idx, s_msg in enumerate(sent_messages):
                if idx >= len(source_chunks):
                    break
                fallback_reply = target_reply_id if idx == 0 else None
                await push_message_to_stream(
                    redis_client=self.redis_client,
                    message=s_msg,
                    is_self=True,
                    reply_to_message_id=fallback_reply,
                    text_override=source_chunks[idx],
                    bot_id=sender_bot.id,
                )

            # 更新冷却与重置计数器 (绑定群本地时区)
            await self.state.set_intervention_cooldown(
                chat_id=chat_id,
                track=track,
                cooldown_seconds=cooldown_sec,
                timezone_str=chat.timezone,
            )
            logger.info(
                "✅ 群组 %s 成功完成主动介入 (%s), 回复目标消息 %s, 发出 Bot 消息: %s",
                chat_id,
                decision.decision,
                target_reply_id,
                sent_msg_ids,
            )
            return True

        return False

    async def run_once(self) -> int:
        """单次拉取并处理已到期的延迟任务 (数据库会话下沉至单任务级别，杜绝长耗时连接霸占与级联事务污染)"""
        tasks = await self.state.pop_due_tasks(limit=5)
        if not tasks:
            return 0

        handled_count = 0
        for task in tasks:
            logger.info("处理主动交互任务: %s", task.get("task_id"))
            try:
                async with self.session_factory() as session:
                    success = await self.process_task(session, task)
                    if success:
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
