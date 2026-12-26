"""用户语义记忆、个人隐私设置、后台提炼游标与群公共常识 ORM 模型。"""

from datetime import datetime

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
    func,
)
from sqlalchemy import text as sa_text
from sqlalchemy.orm import Mapped, mapped_column

from src.db.base import Base
from src.db.user_memory_constants import (
    DEFAULT_GROUP_MEMORY_CATEGORY,
    GROUP_MEMORY_CONTENT_MAX_LEN,
    SOURCE_INFERRED,
    STATUS_ACTIVE,
    USER_MEMORY_CONTENT_MAX_LEN,
)


class UserMemory(Base):
    """群内隔离的用户语义画像与偏好记忆表（按 chat_id + user_id 强隔离）。"""

    __tablename__ = "user_memories"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    chat_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("chats.chat_id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    category: Mapped[str] = mapped_column(String(16), nullable=False)
    content: Mapped[str] = mapped_column(String(USER_MEMORY_CONTENT_MAX_LEN), nullable=False)
    source_type: Mapped[str] = mapped_column(
        String(16), default=SOURCE_INFERRED, server_default=SOURCE_INFERRED, nullable=False
    )
    status: Mapped[str] = mapped_column(
        String(16), default=STATUS_ACTIVE, server_default=STATUS_ACTIVE, nullable=False
    )
    confidence: Mapped[float] = mapped_column(
        Float, default=1.0, server_default="1.0", nullable=False
    )
    source_message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    source_message_time: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_confirmed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        CheckConstraint(
            "category IN ('preference', 'profile', 'fact', 'status')",
            name="ck_user_memories_category",
        ),
        CheckConstraint(
            "source_type IN ('explicit', 'inferred')",
            name="ck_user_memories_source_type",
        ),
        CheckConstraint(
            "status IN ('active', 'superseded', 'expired', 'deleted')",
            name="ck_user_memories_status",
        ),
        CheckConstraint(
            "confidence >= 0.0 AND confidence <= 1.0",
            name="ck_user_memories_confidence_range",
        ),
        CheckConstraint(
            "length(trim(content)) > 0",
            name="ck_user_memories_content_non_empty",
        ),
        Index(
            "idx_user_memories_chat_user_active",
            "chat_id",
            "user_id",
            "category",
            sa_text("updated_at DESC"),
            postgresql_where=sa_text("status = 'active'"),
        ),
        Index(
            "idx_user_memories_chat_source_msg",
            "chat_id",
            "source_message_id",
            postgresql_where=sa_text("source_message_id IS NOT NULL"),
        ),
        Index(
            "idx_user_memories_expires_at",
            "expires_at",
            postgresql_where=sa_text("status = 'active' AND expires_at IS NOT NULL"),
        ),
    )


class UserMemorySetting(Base):
    """按 (chat_id, user_id) 隔离的个人记忆隐私与采集开关表（稀疏表，默认全开）。"""

    __tablename__ = "user_memory_settings"

    chat_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("chats.chat_id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    memory_enabled: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=sa_text("true"), nullable=False
    )
    auto_extract_enabled: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=sa_text("true"), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class ChatMemoryCursor(Base):
    """单群后台异步提炼游标与每日批次计数表（不污染 dialogue_chunks 热表）。"""

    __tablename__ = "chat_memory_cursors"

    chat_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("chats.chat_id", ondelete="CASCADE"), primary_key=True
    )
    last_processed_chunk_id: Mapped[int] = mapped_column(
        BigInteger, default=0, server_default="0", nullable=False
    )
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    daily_extract_runs: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    daily_reset_date: Mapped[str | None] = mapped_column(String(16), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class GroupMemory(Base):
    """群级公共常识记忆表（群黑话、群规约定、群项目背景；仅群管/超管可编辑）。"""

    __tablename__ = "group_memories"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    chat_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("chats.chat_id", ondelete="CASCADE"), nullable=False
    )
    category: Mapped[str] = mapped_column(
        String(16),
        default=DEFAULT_GROUP_MEMORY_CATEGORY,
        server_default=DEFAULT_GROUP_MEMORY_CATEGORY,
        nullable=False,
    )
    content: Mapped[str] = mapped_column(String(GROUP_MEMORY_CONTENT_MAX_LEN), nullable=False)
    created_by_user_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    status: Mapped[str] = mapped_column(
        String(16), default=STATUS_ACTIVE, server_default=STATUS_ACTIVE, nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        CheckConstraint(
            "category IN ('lore', 'rule', 'context')",
            name="ck_group_memories_category",
        ),
        CheckConstraint(
            "status IN ('active', 'deleted')",
            name="ck_group_memories_status",
        ),
        CheckConstraint(
            "length(trim(content)) > 0",
            name="ck_group_memories_content_non_empty",
        ),
        Index(
            "idx_group_memories_chat_active",
            "chat_id",
            sa_text("updated_at DESC"),
            postgresql_where=sa_text("status = 'active'"),
        ),
    )
