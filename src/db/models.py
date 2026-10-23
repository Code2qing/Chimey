from datetime import datetime

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class User(Base):
    """全局用户档案与历史别名池（基于不可变 user_id 解决频繁更名问题）"""
    __tablename__ = "users"

    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)  # Telegram 全局唯一且不可变 ID
    current_full_name: Mapped[str] = mapped_column(String(128), nullable=False)
    current_username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    historical_names: Mapped[list[str]] = mapped_column(JSONB, default=list, nullable=False)
    historical_usernames: Mapped[list[str]] = mapped_column(JSONB, default=list, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (
        Index("idx_users_current_full_name", "current_full_name"),
        Index("idx_users_current_username", "current_username"),
        Index("idx_users_historical_names_gin", "historical_names", postgresql_using="gin"),
        Index("idx_users_historical_usernames_gin", "historical_usernames", postgresql_using="gin"),
    )


class Chat(Base):
    """群组配置与元数据表"""
    __tablename__ = "chats"

    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)  # Telegram 群组 ID
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    system_prompt: Mapped[str | None] = mapped_column(Text, nullable=True)
    timezone: Mapped[str] = mapped_column(String(64), default="Asia/Shanghai", nullable=False)
    ingestion_source: Mapped[str] = mapped_column(
        String(16), default="bot", nullable=False
    )  # 消息导入源: 'bot' (默认) 或 'userbot'
    is_active: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # Agent 问答流控：群级并发数、24h 窗口限额与个人滑动窗口（均可在管理面板按群配置）
    agent_max_concurrency: Mapped[int] = mapped_column(Integer, default=2, nullable=False)
    agent_daily_limit: Mapped[int] = mapped_column(Integer, default=60, nullable=False)
    agent_user_rate_limit_count: Mapped[int] = mapped_column(Integer, default=5, nullable=False)
    agent_user_rate_limit_window: Mapped[int] = mapped_column(Integer, default=600, nullable=False)
    # AI 主动加入群聊讨论 (Proactive Chat) 配置
    proactive_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    proactive_mode: Mapped[str] = mapped_column(String(32), default="all", nullable=False)
    proactive_cooldown_utility: Mapped[int] = mapped_column(Integer, default=1800, nullable=False)
    proactive_cooldown_banter: Mapped[int] = mapped_column(Integer, default=7200, nullable=False)
    proactive_min_message_gap: Mapped[int] = mapped_column(Integer, default=20, nullable=False)
    proactive_max_daily_banter: Mapped[int] = mapped_column(Integer, default=3, nullable=False)
    proactive_quiet_hours: Mapped[str | None] = mapped_column(String(32), default="01:00-08:00", nullable=True)
    proactive_negative_feedback_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    messages: Mapped[list["Message"]] = relationship(
        back_populates="chat", cascade="all, delete-orphan"
    )
    chunks: Mapped[list["DialogueChunk"]] = relationship(
        back_populates="chat", cascade="all, delete-orphan"
    )
    llm_config: Mapped["ChatLLMConfig | None"] = relationship(
        back_populates="chat", cascade="all, delete-orphan", uselist=False
    )


class ChatLLMConfig(Base):
    """按群独立 LLM 配置（超管专属）。整行不存在 = 全部继承全局配置。

    主配置三件套 (model / api_key_enc / api_base) 整套必填；
    视觉配置为可选子集：vision_model 为空 = 视觉全部继承全局，
    一旦填写 vision_model / vision_api_key_enc 任一，则两者必填。
    """

    __tablename__ = "chat_llm_configs"

    chat_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("chats.chat_id", ondelete="CASCADE"), primary_key=True
    )
    # 主问答 LLM
    model: Mapped[str] = mapped_column(String(128), nullable=False)
    api_key_enc: Mapped[str] = mapped_column(Text, nullable=False)  # Fernet 加密后的 API Key
    api_base: Mapped[str] = mapped_column(String(256), nullable=False)
    reasoning_effort: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # 视觉多模态（可选子集；vision_model 为空 = 继承全局，填了则 model/key/base 三件套必填）
    vision_mode: Mapped[str | None] = mapped_column(String(16), nullable=True)
    vision_model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    vision_api_key_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    vision_api_base: Mapped[str | None] = mapped_column(String(256), nullable=True)
    vision_timeout: Mapped[float | None] = mapped_column(nullable=True)
    # 打分模型（主动交互决策轻量模型，可选子集；scorer_model 为空 = 继承全局 PROACTIVE_LLM_* → 本群主配置）
    scorer_model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    scorer_api_key_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    scorer_api_base: Mapped[str | None] = mapped_column(String(256), nullable=True)
    scorer_reasoning_effort: Mapped[str | None] = mapped_column(String(16), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    chat: Mapped["Chat"] = relationship(back_populates="llm_config")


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
        Index("idx_messages_chat_created_user", "chat_id", "created_at", "full_name"),
        Index("idx_messages_chat_user_id", "chat_id", "user_id"),
        Index("idx_messages_reply", "chat_id", "reply_to_message_id"),
        Index("idx_messages_media_type", "chat_id", "media_type"),
        Index(
            "idx_messages_text_trgm",
            "text",
            postgresql_using="gin",
            postgresql_ops={"text": "gin_trgm_ops"},
        ),
    )


class DialogueChunk(Base):
    """会话分块长期记忆表（无 summary 字段，纯规则聚合 raw_content 并整块单次 Embedding）"""
    __tablename__ = "dialogue_chunks"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    chat_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("chats.chat_id", ondelete="CASCADE"), nullable=False
    )
    raw_content: Mapped[str] = mapped_column(
        Text, nullable=False
    )  # 对话片段原始内容拼接: "[时间] 发言人: 内容\n..."
    start_message_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    end_message_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    start_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    end_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    embedding: Mapped[list[float]] = mapped_column(
        Vector(1024), nullable=False
    )  # 整个分块一体化向量 (Qwen3-Embedding 1024 维，整块计算一次，避免单条碎消息重复 Embedding)
    # 不可变发言人列表：支持 @> ARRAY[user_id] 毫秒级结构化过滤
    participant_user_ids: Mapped[list[int]] = mapped_column(
        ARRAY(BigInteger), default=list, nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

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
        Index("idx_chunks_participants_gin", "participant_user_ids", postgresql_using="gin"),
        Index(
            "idx_chunks_chat_raw_trgm",
            "chat_id",
            "raw_content",
            postgresql_using="gin",
            postgresql_ops={"raw_content": "gin_trgm_ops"},
        ),
    )
