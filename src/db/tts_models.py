"""TTS 语音服务供应商、音色注册表与按群/全局语音配置 ORM 模型。"""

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
    Text,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from src.db.base import Base


class TTSProvider(Base):
    """TTS 语音服务供应商表（超管私聊控制台统一维护，支持多协议扩展）。"""

    __tablename__ = "tts_providers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    protocol: Mapped[str] = mapped_column(
        String(32), default="openai_compat", nullable=False
    )  # 协议驱动标识：openai_compat，后续可扩展 fish_native / elevenlabs 等
    api_base: Mapped[str] = mapped_column(String(256), nullable=False)
    api_key_enc: Mapped[str] = mapped_column(Text, nullable=False)  # Fernet 对称加密存储
    extra_headers: Mapped[dict[str, str]] = mapped_column(
        JSONB, default=dict, nullable=False
    )  # 可选自定义透传头（如 {"X-Fish-Latency": "normal"}）
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    voices: Mapped[list["TTSVoice"]] = relationship(
        back_populates="provider", cascade="all, delete-orphan"
    )


class TTSVoice(Base):
    """TTS 音色与模型配置表（归属指定 TTSProvider，含情绪控制语法能力与按字节单价）。"""

    __tablename__ = "tts_voices"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    provider_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("tts_providers.id", ondelete="CASCADE"), nullable=False
    )
    display_name: Mapped[str] = mapped_column(String(128), nullable=False)
    model_key: Mapped[str] = mapped_column(String(128), nullable=False)
    voice_id: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    emotion_syntax: Mapped[str] = mapped_column(
        String(32), default="fish_s3", nullable=False
    )  # 情绪控制语法：fish_s3 | none
    speed: Mapped[float] = mapped_column(Float, default=1.0, nullable=False)
    response_format: Mapped[str] = mapped_column(String(16), default="opus", nullable=False)
    price_per_m_bytes: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    provider: Mapped["TTSProvider"] = relationship(back_populates="voices")

    __table_args__ = (
        Index("idx_tts_voices_provider_id", "provider_id"),
        CheckConstraint("speed > 0", name="ck_tts_voices_speed_positive"),
        CheckConstraint("price_per_m_bytes >= 0", name="ck_tts_voices_price_non_negative"),
    )


class ChatTTSConfig(Base):
    """全局默认 (chat_id=0) 与按群独立 (chat_id!=0) 语音生成开关、音色覆盖与双阈值配置表。"""

    __tablename__ = "chat_tts_configs"

    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    voice_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("tts_voices.id", ondelete="SET NULL"), nullable=True
    )
    auto_max_chars: Mapped[int | None] = mapped_column(Integer, nullable=True)
    explicit_max_chars: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    voice: Mapped["TTSVoice | None"] = relationship(foreign_keys=[voice_id])

    __table_args__ = (
        CheckConstraint(
            "auto_max_chars IS NULL OR auto_max_chars >= 0",
            name="ck_chat_tts_configs_auto_max_non_negative",
        ),
        CheckConstraint(
            "explicit_max_chars IS NULL OR explicit_max_chars >= 1",
            name="ck_chat_tts_configs_explicit_max_positive",
        ),
    )
