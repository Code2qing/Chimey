"""Add PostgreSQL persistence tables for MCP OAuth 2.1 (clients, pending auths, OTP events, codes, tokens).

Revision ID: 0002_mcp_oauth_tables
Revises: 0001_initial_schema
Create Date: 2026-12-21 06:10:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0002_mcp_oauth_tables"
down_revision: str | None = "0001_initial_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _create_clients_and_pending_tables() -> None:
    op.create_table(
        "mcp_oauth_clients",
        sa.Column("client_id", sa.String(length=128), nullable=False),
        sa.Column("client_secret_enc", sa.Text(), nullable=True),
        sa.Column("client_name", sa.String(length=256), nullable=True),
        sa.Column(
            "client_metadata",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("client_id"),
    )
    op.create_index("idx_mcp_oauth_clients_last_used_at", "mcp_oauth_clients", ["last_used_at"])
    op.create_index("idx_mcp_oauth_clients_created_at", "mcp_oauth_clients", ["created_at"])

    op.create_table(
        "mcp_oauth_pending_auths",
        sa.Column("txn_id", sa.String(length=128), nullable=False),
        sa.Column("csrf_token_hash", sa.String(length=64), nullable=False),
        sa.Column("client_id", sa.String(length=128), nullable=False),
        sa.Column("client_name", sa.String(length=256), nullable=True),
        sa.Column("redirect_uri", sa.Text(), nullable=False),
        sa.Column(
            "redirect_uri_provided_explicitly",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column("state", sa.Text(), nullable=True),
        sa.Column(
            "scopes",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("code_challenge", sa.String(length=256), nullable=False),
        sa.Column("resource", sa.Text(), nullable=True),
        sa.Column("otp_hash", sa.String(length=64), nullable=True),
        sa.Column("otp_sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("otp_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("otp_attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("otp_send_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["client_id"], ["mcp_oauth_clients.client_id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("txn_id"),
    )
    op.create_index(
        "idx_mcp_oauth_pending_auths_client_id", "mcp_oauth_pending_auths", ["client_id"]
    )
    op.create_index(
        "idx_mcp_oauth_pending_auths_expires_at", "mcp_oauth_pending_auths", ["expires_at"]
    )

    op.create_table(
        "mcp_oauth_otp_events",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column(
            "sent_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("idx_mcp_oauth_otp_events_sent_at", "mcp_oauth_otp_events", ["sent_at"])


def _create_codes_and_tokens_tables() -> None:
    op.create_table(
        "mcp_oauth_codes",
        sa.Column("code_hash", sa.String(length=64), nullable=False),
        sa.Column("client_id", sa.String(length=128), nullable=False),
        sa.Column(
            "scopes",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("code_challenge", sa.String(length=256), nullable=False),
        sa.Column("redirect_uri", sa.Text(), nullable=False),
        sa.Column(
            "redirect_uri_provided_explicitly",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column("resource", sa.Text(), nullable=True),
        sa.Column("subject", sa.String(length=128), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["client_id"], ["mcp_oauth_clients.client_id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("code_hash"),
    )
    op.create_index("idx_mcp_oauth_codes_client_id", "mcp_oauth_codes", ["client_id"])
    op.create_index("idx_mcp_oauth_codes_expires_at", "mcp_oauth_codes", ["expires_at"])

    op.create_table(
        "mcp_oauth_tokens",
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("token_type", sa.String(length=16), nullable=False),
        sa.Column("family_id", sa.String(length=64), nullable=False),
        sa.Column("client_id", sa.String(length=128), nullable=False),
        sa.Column(
            "scopes",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("resource", sa.Text(), nullable=True),
        sa.Column("subject", sa.String(length=128), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("token_type IN ('access', 'refresh')", name="ck_mcp_oauth_tokens_type"),
        sa.ForeignKeyConstraint(["client_id"], ["mcp_oauth_clients.client_id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("token_hash"),
    )
    op.create_index("idx_mcp_oauth_tokens_family_id", "mcp_oauth_tokens", ["family_id"])
    op.create_index("idx_mcp_oauth_tokens_expires_at", "mcp_oauth_tokens", ["expires_at"])
    op.create_index(
        "idx_mcp_oauth_tokens_type_expires", "mcp_oauth_tokens", ["token_type", "expires_at"]
    )
    op.create_index("idx_mcp_oauth_tokens_client_id", "mcp_oauth_tokens", ["client_id"])
    op.create_index(
        "idx_mcp_oauth_tokens_revoked_at",
        "mcp_oauth_tokens",
        ["revoked_at"],
        postgresql_where=sa.text("revoked_at IS NOT NULL"),
    )


def upgrade() -> None:
    _create_clients_and_pending_tables()
    _create_codes_and_tokens_tables()


def downgrade() -> None:
    op.drop_index("idx_mcp_oauth_tokens_revoked_at", table_name="mcp_oauth_tokens")
    op.drop_index("idx_mcp_oauth_tokens_client_id", table_name="mcp_oauth_tokens")
    op.drop_index("idx_mcp_oauth_tokens_type_expires", table_name="mcp_oauth_tokens")
    op.drop_index("idx_mcp_oauth_tokens_expires_at", table_name="mcp_oauth_tokens")
    op.drop_index("idx_mcp_oauth_tokens_family_id", table_name="mcp_oauth_tokens")
    op.drop_table("mcp_oauth_tokens")

    op.drop_index("idx_mcp_oauth_codes_expires_at", table_name="mcp_oauth_codes")
    op.drop_index("idx_mcp_oauth_codes_client_id", table_name="mcp_oauth_codes")
    op.drop_table("mcp_oauth_codes")

    op.drop_index("idx_mcp_oauth_otp_events_sent_at", table_name="mcp_oauth_otp_events")
    op.drop_table("mcp_oauth_otp_events")

    op.drop_index("idx_mcp_oauth_pending_auths_expires_at", table_name="mcp_oauth_pending_auths")
    op.drop_index("idx_mcp_oauth_pending_auths_client_id", table_name="mcp_oauth_pending_auths")
    op.drop_table("mcp_oauth_pending_auths")

    op.drop_index("idx_mcp_oauth_clients_created_at", table_name="mcp_oauth_clients")
    op.drop_index("idx_mcp_oauth_clients_last_used_at", table_name="mcp_oauth_clients")
    op.drop_table("mcp_oauth_clients")
