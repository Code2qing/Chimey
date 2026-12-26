from datetime import datetime

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy import text as sa_text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from src.config import settings
from src.db.base import Base
from src.db.mcp_oauth_models import (  # noqa: F401
    MCPOAuthClient,
    MCPOAuthCode,
    MCPOAuthOTPEvent,
    MCPOAuthPendingAuth,
    MCPOAuthToken,
)
from src.db.report_models import ChatReportConfig  # noqa: F401
from src.db.search_constants import (
    BIGM_MESSAGES_INDEX_NAME,
    BIGM_USERS_INDEX_NAME,
    BM25_CHUNKS_INDEX_NAME,
    BM25_TEXT_CONFIG,
)
from src.db.tts_models import ChatTTSConfig, TTSProvider, TTSVoice  # noqa: F401
from src.db.user_memory_models import (  # noqa: F401
    ChatMemoryCursor,
    GroupMemory,
    UserMemory,
    UserMemorySetting,
)


class User(Base):
    """全局用户档案与历史别名池（基于不可变 user_id 解决频繁更名问题）"""

    __tablename__ = "users"

    user_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True
    )  # Telegram 全局唯一且不可变 ID
    current_full_name: Mapped[str] = mapped_column(String(128), nullable=False)
    current_username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    historical_names: Mapped[list[str]] = mapped_column(JSONB, default=list, nullable=False)
    historical_usernames: Mapped[list[str]] = mapped_column(JSONB, default=list, nullable=False)
    alias_search_text: Mapped[str] = mapped_column(
        Text, default="", server_default="", nullable=False
    )  # 归一化小写别名检索串（\n 分隔，供 pg_bigm GIN 索引精确加速 LIKE 子串匹配）
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (
        Index(
            BIGM_USERS_INDEX_NAME,
            sa_text("alias_search_text gin_bigm_ops"),
            postgresql_using="gin",
        ),
    )


class PersonaPreset(Base):
    """全局预设人设模板表（超管私聊控制台统一维护，支持群组动态引用绑定）"""

    __tablename__ = "persona_presets"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    description: Mapped[str | None] = mapped_column(String(256), nullable=True)
    prompt: Mapped[str] = mapped_column(Text, nullable=False)
    tts_voice_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("tts_voices.id", ondelete="SET NULL"), nullable=True
    )  # 可选绑定的默认 TTS 音色 ID（优先级低于群级覆写、高于全局默认）
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    tts_voice: Mapped["TTSVoice | None"] = relationship(foreign_keys=[tts_voice_id])
    chats: Mapped[list["Chat"]] = relationship(
        back_populates="persona_preset", passive_deletes=True
    )

    __table_args__ = (
        CheckConstraint(
            "length(trim(prompt)) > 0",
            name="ck_persona_presets_prompt_non_empty",
        ),
        Index("idx_persona_presets_tts_voice_id", "tts_voice_id"),
    )


class Chat(Base):
    """群组配置与元数据表"""

    __tablename__ = "chats"

    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)  # Telegram 群组 ID
    bot_id: Mapped[int | None] = mapped_column(
        BigInteger, nullable=True
    )  # 归属的主服务 Bot ID（不设外键，对应 .env 声明的 Telegram Bot ID）
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    system_prompt: Mapped[str | None] = mapped_column(Text, nullable=True)
    persona_preset_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("persona_presets.id", ondelete="SET NULL"), nullable=True
    )  # 绑定的预设人设 ID（与 system_prompt 互斥）
    timezone: Mapped[str] = mapped_column(String(64), default="Asia/Shanghai", nullable=False)
    language: Mapped[str | None] = mapped_column(String(16), default=None, nullable=True)
    ingestion_source: Mapped[str] = mapped_column(
        String(16), default="bot", nullable=False
    )  # 消息导入源: 'bot' (默认) 或 'userbot'
    is_active: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # Agent 问答流控：群级并发数、每日积分限额、每日问答次数保底（均按群时区 00:00 重置）、个人滑动窗口与按群最大迭代轮数
    agent_max_concurrency: Mapped[int] = mapped_column(Integer, default=2, nullable=False)
    agent_daily_limit: Mapped[float] = mapped_column(Float, default=1000.0, nullable=False)
    agent_daily_question_limit: Mapped[int] = mapped_column(Integer, default=200, nullable=False)
    agent_user_rate_limit_count: Mapped[int] = mapped_column(Integer, default=5, nullable=False)
    agent_user_rate_limit_window: Mapped[int] = mapped_column(Integer, default=600, nullable=False)
    agent_max_iterations: Mapped[int | None] = mapped_column(Integer, default=None, nullable=True)
    # AI 主动加入群聊讨论 (Proactive Chat) 配置
    proactive_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    proactive_mode: Mapped[str] = mapped_column(String(32), default="all", nullable=False)
    proactive_cooldown_utility: Mapped[int] = mapped_column(Integer, default=1800, nullable=False)
    proactive_cooldown_banter: Mapped[int] = mapped_column(Integer, default=7200, nullable=False)
    proactive_min_message_gap: Mapped[int] = mapped_column(Integer, default=20, nullable=False)
    proactive_max_daily_banter: Mapped[int] = mapped_column(Integer, default=3, nullable=False)
    proactive_velocity_window_seconds: Mapped[int] = mapped_column(
        Integer, default=120, nullable=False
    )
    proactive_velocity_msg_threshold: Mapped[int] = mapped_column(
        Integer, default=20, nullable=False
    )
    proactive_velocity_user_threshold: Mapped[int] = mapped_column(
        Integer, default=3, nullable=False
    )
    proactive_utility_delay_seconds: Mapped[float] = mapped_column(
        Float, default=60.0, nullable=False
    )
    proactive_banter_delay_seconds: Mapped[float] = mapped_column(
        Float, default=10.0, nullable=False
    )
    proactive_quiet_hours: Mapped[str | None] = mapped_column(
        String(32), default="01:00-08:00", nullable=True
    )
    proactive_negative_feedback_count: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False
    )
    # 用户语义记忆配置（默认关闭，按群开启 explicit_only / interactive / auto_background）
    user_memory_mode: Mapped[str] = mapped_column(
        String(20), default="off", server_default="off", nullable=False
    )
    user_memory_max_items: Mapped[int] = mapped_column(
        Integer, default=30, server_default="30", nullable=False
    )
    user_memory_daily_extract_limit: Mapped[int] = mapped_column(
        Integer, default=20, server_default="20", nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    persona_preset: Mapped["PersonaPreset | None"] = relationship(back_populates="chats")
    messages: Mapped[list["Message"]] = relationship(
        back_populates="chat", cascade="all, delete-orphan"
    )
    chunks: Mapped[list["DialogueChunk"]] = relationship(
        back_populates="chat", cascade="all, delete-orphan"
    )

    __table_args__ = (
        Index("idx_chats_bot_id", "bot_id"),
        Index("idx_chats_persona_preset_id", "persona_preset_id"),
        CheckConstraint(
            "agent_max_iterations IS NULL OR (agent_max_iterations >= 1 AND agent_max_iterations <= 20)",
            name="ck_chats_agent_max_iterations_range",
        ),
        CheckConstraint(
            "proactive_velocity_window_seconds >= 10",
            name="ck_chats_proactive_velocity_window_min",
        ),
        CheckConstraint(
            "proactive_velocity_msg_threshold >= 1",
            name="ck_chats_proactive_velocity_msg_min",
        ),
        CheckConstraint(
            "proactive_velocity_user_threshold >= 1",
            name="ck_chats_proactive_velocity_user_min",
        ),
        CheckConstraint(
            "proactive_utility_delay_seconds >= 0",
            name="ck_chats_proactive_utility_delay_non_neg",
        ),
        CheckConstraint(
            "proactive_banter_delay_seconds >= 0",
            name="ck_chats_proactive_banter_delay_non_neg",
        ),
        CheckConstraint(
            "user_memory_mode IN ('off', 'explicit_only', 'interactive', 'auto_background')",
            name="ck_chats_user_memory_mode",
        ),
        CheckConstraint(
            "user_memory_max_items >= 5 AND user_memory_max_items <= 60",
            name="ck_chats_user_memory_max_items_range",
        ),
        CheckConstraint(
            "user_memory_daily_extract_limit >= 0",
            name="ck_chats_user_memory_daily_extract_non_neg",
        ),
    )


class SystemConfig(Base):
    """全局运行期动态配置键值表（启动预热至进程内存，敏感凭据 Fernet 对称加密存储）"""

    __tablename__ = "system_configs"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_secret: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class LLMProvider(Base):
    """LLM 模型供应商表（超管私聊控制台统一维护）"""

    __tablename__ = "llm_providers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    protocol: Mapped[str] = mapped_column(
        String(32), default="openai_compat", server_default="openai_compat", nullable=False
    )  # 协议适配器标识：openai_compat | anthropic | gemini
    api_base: Mapped[str] = mapped_column(String(256), nullable=False)
    api_key_enc: Mapped[str] = mapped_column(Text, nullable=False)  # Fernet 对称加密存储
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    models: Mapped[list["LLMModel"]] = relationship(
        back_populates="provider", cascade="all, delete-orphan"
    )


class LLMModel(Base):
    """LLM 模型注册、能力标签与三档 Token 积分定价表"""

    __tablename__ = "llm_models"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    provider_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("llm_providers.id", ondelete="CASCADE"), nullable=False
    )
    model_key: Mapped[str] = mapped_column(String(128), nullable=False)
    display_name: Mapped[str] = mapped_column(String(128), nullable=False)
    supports_vision: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    supports_reasoning: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    input_price_per_m: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    cached_input_price_per_m: Mapped[float | None] = mapped_column(Float, nullable=True)
    output_price_per_m: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    provider: Mapped["LLMProvider"] = relationship(back_populates="models")

    __table_args__ = (
        UniqueConstraint("provider_id", "model_key", name="uq_llm_models_provider_key"),
    )


class ChatLLMConfig(Base):
    """全局默认 (chat_id=0) 与按群独立 (chat_id!=0) LLM 角色槽位绑定表"""

    __tablename__ = "chat_llm_configs"

    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    main_model_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("llm_models.id", ondelete="SET NULL"), nullable=True
    )
    main_reasoning_effort: Mapped[str | None] = mapped_column(String(16), nullable=True)
    scorer_model_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("llm_models.id", ondelete="SET NULL"), nullable=True
    )
    scorer_reasoning_effort: Mapped[str | None] = mapped_column(String(16), nullable=True)
    vision_model_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("llm_models.id", ondelete="SET NULL"), nullable=True
    )
    memory_model_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("llm_models.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    main_model: Mapped["LLMModel | None"] = relationship(foreign_keys=[main_model_id])
    scorer_model: Mapped["LLMModel | None"] = relationship(foreign_keys=[scorer_model_id])
    vision_model: Mapped["LLMModel | None"] = relationship(foreign_keys=[vision_model_id])
    memory_model: Mapped["LLMModel | None"] = relationship(foreign_keys=[memory_model_id])


class LLMUsageLog(Base):
    """LLM Token 消耗与积分结算持久化流水表（Single Source of Truth）"""

    __tablename__ = "llm_usage_logs"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    user_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    scene: Mapped[str] = mapped_column(String(32), nullable=False)
    counts_toward_quota: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    provider_name: Mapped[str] = mapped_column(String(64), nullable=False)
    model_key: Mapped[str] = mapped_column(String(128), nullable=False)
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    cached_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    credits_cost: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        Index(
            "idx_llm_usage_chat_quota_time",
            "chat_id",
            "counts_toward_quota",
            "created_at",
        ),
    )


class Message(Base):
    """原始消息事实表（支持富媒体多模态元数据与 Reply 引用树）"""

    __tablename__ = "messages"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    chat_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("chats.chat_id", ondelete="CASCADE"), nullable=False
    )
    message_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    full_name: Mapped[str] = mapped_column(String(128), nullable=False)
    reply_to_message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    text: Mapped[str] = mapped_column(Text, nullable=False)  # 文本原内容或富媒体语义占位符
    media_type: Mapped[str] = mapped_column(
        String(32), default="text", nullable=False
    )  # text, photo, document, voice, video, sticker
    media_meta: Mapped[dict] = mapped_column(
        JSONB, default=dict, nullable=False
    )  # 存储 file_id, file_name, mime_type, forward 等
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    is_bot: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_self: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    chunked: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False
    )  # 标记是否已被 ChunkerWorker 聚合分块

    chat: Mapped["Chat"] = relationship(back_populates="messages")

    __table_args__ = (
        UniqueConstraint("chat_id", "message_id", name="uq_chat_message"),
        Index("idx_messages_chat_created_msg", "chat_id", "created_at", "message_id"),
        Index(
            "idx_messages_chat_user_created_msg",
            "chat_id",
            "user_id",
            "created_at",
            "message_id",
        ),
        Index(
            "idx_messages_reply_not_null",
            "chat_id",
            "reply_to_message_id",
            "message_id",
            postgresql_where=sa_text("reply_to_message_id IS NOT NULL"),
        ),
        Index(
            "idx_messages_unchunked_chat_created_msg",
            "chat_id",
            "created_at",
            "message_id",
            postgresql_where=sa_text("chunked IS FALSE"),
        ),
        Index(
            BIGM_MESSAGES_INDEX_NAME,
            "chat_id",
            sa_text("lower(text) gin_bigm_ops"),
            postgresql_using="gin",
        ),
    )


class DialogueChunk(Base):
    """会话分块长期记忆表（仅存检索索引与消息边界，正文按需从 messages + users 实时回查拼装）"""

    __tablename__ = "dialogue_chunks"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    chat_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("chats.chat_id", ondelete="CASCADE"), nullable=False
    )
    search_text: Mapped[str] = mapped_column(
        Text, default="", server_default="", nullable=False
    )  # 清洗元数据后的本地 jieba 预分词文本（空格分隔，供 pg_textsearch simple BM25 索引）
    start_message_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    end_message_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    start_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    end_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    embedding: Mapped[list[float] | None] = mapped_column(
        Vector(settings.EMBEDDING_DIMENSIONS), nullable=True
    )  # 整个分块一体化向量（可空：纯文本分块即时支持 BM25，开启 Embedding 后异步补齐）
    # 不可变发言人列表：支持 @> ARRAY[user_id] 毫秒级结构化过滤
    participant_user_ids: Mapped[list[int]] = mapped_column(
        ARRAY(BigInteger), default=list, nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    chat: Mapped["Chat"] = relationship(back_populates="chunks")

    __table_args__ = (
        Index(
            "idx_chunks_embedding",
            "embedding",
            postgresql_using="hnsw",
            postgresql_with={"m": 16, "ef_construction": 64},
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
        Index("idx_chunks_chat_time", "chat_id", "start_time", "end_time"),
        Index("idx_chunks_chat_end_time", "chat_id", "end_time"),
        Index(
            "idx_chunks_unembedded_end_time",
            sa_text("end_time DESC"),
            sa_text("id DESC"),
            postgresql_where=sa_text("embedding IS NULL"),
        ),
        Index("idx_chunks_participants_gin", "participant_user_ids", postgresql_using="gin"),
        Index(
            BM25_CHUNKS_INDEX_NAME,
            "search_text",
            postgresql_using="bm25",
            postgresql_with={"text_config": f"'{BM25_TEXT_CONFIG}'"},
        ),
    )
