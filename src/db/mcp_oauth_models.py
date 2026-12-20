"""MCP OAuth 2.1 持久化 ORM 模型（动态客户端、待核验授权事务、验证码限流事件、授权码与令牌）。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    func,
)
from sqlalchemy import text as sa_text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from src.db.base import Base


class MCPOAuthClient(Base):
    """动态注册（DCR）的 MCP OAuth 客户端表。"""

    __tablename__ = "mcp_oauth_clients"

    client_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    client_secret_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    client_name: Mapped[str | None] = mapped_column(String(256), nullable=True)
    client_metadata: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        default=dict,
        server_default=sa_text("'{}'::jsonb"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("idx_mcp_oauth_clients_last_used_at", "last_used_at"),
        Index("idx_mcp_oauth_clients_created_at", "created_at"),
    )


class MCPOAuthPendingAuth(Base):
    """等待 Telegram 一次性验证码确认的 OAuth 授权事务表。"""

    __tablename__ = "mcp_oauth_pending_auths"

    txn_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    csrf_token_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    client_id: Mapped[str] = mapped_column(
        String(128),
        ForeignKey("mcp_oauth_clients.client_id", ondelete="CASCADE"),
        nullable=False,
    )
    client_name: Mapped[str | None] = mapped_column(String(256), nullable=True)
    redirect_uri: Mapped[str] = mapped_column(Text, nullable=False)
    redirect_uri_provided_explicitly: Mapped[bool] = mapped_column(
        Boolean,
        default=True,
        server_default=sa_text("true"),
        nullable=False,
    )
    state: Mapped[str | None] = mapped_column(Text, nullable=True)
    scopes: Mapped[list[str]] = mapped_column(
        JSONB,
        default=list,
        server_default=sa_text("'[]'::jsonb"),
        nullable=False,
    )
    code_challenge: Mapped[str] = mapped_column(String(256), nullable=False)
    resource: Mapped[str | None] = mapped_column(Text, nullable=True)
    otp_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    otp_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    otp_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    otp_attempts: Mapped[int] = mapped_column(
        Integer, default=0, server_default=sa_text("0"), nullable=False
    )
    otp_send_count: Mapped[int] = mapped_column(
        Integer, default=0, server_default=sa_text("0"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        Index("idx_mcp_oauth_pending_auths_client_id", "client_id"),
        Index("idx_mcp_oauth_pending_auths_expires_at", "expires_at"),
    )


class MCPOAuthOTPEvent(Base):
    """全局 Telegram 一次性验证码发送事件表（独立于授权事务，防止通过拒绝授权绕过限流）。"""

    __tablename__ = "mcp_oauth_otp_events"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    sent_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (Index("idx_mcp_oauth_otp_events_sent_at", "sent_at"),)


class MCPOAuthCode(Base):
    """一次性 OAuth 授权码表（仅存储 SHA-256 哈希，用后即删）。"""

    __tablename__ = "mcp_oauth_codes"

    code_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    client_id: Mapped[str] = mapped_column(
        String(128),
        ForeignKey("mcp_oauth_clients.client_id", ondelete="CASCADE"),
        nullable=False,
    )
    scopes: Mapped[list[str]] = mapped_column(
        JSONB,
        default=list,
        server_default=sa_text("'[]'::jsonb"),
        nullable=False,
    )
    code_challenge: Mapped[str] = mapped_column(String(256), nullable=False)
    redirect_uri: Mapped[str] = mapped_column(Text, nullable=False)
    redirect_uri_provided_explicitly: Mapped[bool] = mapped_column(
        Boolean,
        default=True,
        server_default=sa_text("true"),
        nullable=False,
    )
    resource: Mapped[str | None] = mapped_column(Text, nullable=True)
    subject: Mapped[str | None] = mapped_column(String(128), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        Index("idx_mcp_oauth_codes_client_id", "client_id"),
        Index("idx_mcp_oauth_codes_expires_at", "expires_at"),
    )


class MCPOAuthToken(Base):
    """OAuth Access Token 与 Refresh Token 持久化表（仅存 SHA-256 哈希，按 family_id 联动吊销）。"""

    __tablename__ = "mcp_oauth_tokens"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    token_type: Mapped[str] = mapped_column(String(16), nullable=False)  # access | refresh
    family_id: Mapped[str] = mapped_column(String(64), nullable=False)
    client_id: Mapped[str] = mapped_column(
        String(128),
        ForeignKey("mcp_oauth_clients.client_id", ondelete="CASCADE"),
        nullable=False,
    )
    scopes: Mapped[list[str]] = mapped_column(
        JSONB,
        default=list,
        server_default=sa_text("'[]'::jsonb"),
        nullable=False,
    )
    resource: Mapped[str | None] = mapped_column(Text, nullable=True)
    subject: Mapped[str | None] = mapped_column(String(128), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        CheckConstraint("token_type IN ('access', 'refresh')", name="ck_mcp_oauth_tokens_type"),
        Index("idx_mcp_oauth_tokens_family_id", "family_id"),
        Index("idx_mcp_oauth_tokens_expires_at", "expires_at"),
        Index("idx_mcp_oauth_tokens_type_expires", "token_type", "expires_at"),
        Index("idx_mcp_oauth_tokens_client_id", "client_id"),
        Index(
            "idx_mcp_oauth_tokens_revoked_at",
            "revoked_at",
            postgresql_where=sa_text("revoked_at IS NOT NULL"),
        ),
    )
