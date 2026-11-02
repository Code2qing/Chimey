"""Add llm_providers, llm_models, llm_usage_logs and rebuild chat_llm_configs

Revision ID: 0011_llm_provider_and_usage
Revises: 0010_btree_gin_trgm_indexes
Create Date: 2026-11-02 23:45:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic. (length <= 32 chars)
revision: str = "0011_llm_provider_and_usage"
down_revision: str | None = "0010_btree_gin_trgm_indexes"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "llm_providers",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("name", sa.String(64), nullable=False),
        sa.Column("api_base", sa.String(256), nullable=False),
        sa.Column("api_key_enc", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("name"),
    )

    op.create_table(
        "llm_models",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("provider_id", sa.Integer(), nullable=False),
        sa.Column("model_key", sa.String(128), nullable=False),
        sa.Column("display_name", sa.String(128), nullable=False),
        sa.Column("supports_vision", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("supports_reasoning", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("input_price_per_m", sa.Float(), server_default="0.0", nullable=False),
        sa.Column("cached_input_price_per_m", sa.Float(), nullable=True),
        sa.Column("output_price_per_m", sa.Float(), server_default="0.0", nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["provider_id"], ["llm_providers.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("provider_id", "model_key", name="uq_llm_models_provider_key"),
    )

    op.drop_table("chat_llm_configs")
    op.create_table(
        "chat_llm_configs",
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("main_model_id", sa.Integer(), nullable=True),
        sa.Column("main_reasoning_effort", sa.String(16), nullable=True),
        sa.Column("scorer_model_id", sa.Integer(), nullable=True),
        sa.Column("scorer_reasoning_effort", sa.String(16), nullable=True),
        sa.Column("vision_model_id", sa.Integer(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["main_model_id"], ["llm_models.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["scorer_model_id"], ["llm_models.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["vision_model_id"], ["llm_models.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("chat_id"),
    )

    op.create_table(
        "llm_usage_logs",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=True),
        sa.Column("message_id", sa.BigInteger(), nullable=True),
        sa.Column("scene", sa.String(32), nullable=False),
        sa.Column("counts_toward_quota", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("provider_name", sa.String(64), nullable=False),
        sa.Column("model_key", sa.String(128), nullable=False),
        sa.Column("prompt_tokens", sa.Integer(), server_default="0", nullable=False),
        sa.Column("cached_tokens", sa.Integer(), server_default="0", nullable=False),
        sa.Column("completion_tokens", sa.Integer(), server_default="0", nullable=False),
        sa.Column("credits_cost", sa.Float(), server_default="0.0", nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "idx_llm_usage_chat_quota_time",
        "llm_usage_logs",
        ["chat_id", "counts_toward_quota", "created_at"],
    )

    op.alter_column(
        "chats",
        "agent_daily_limit",
        existing_type=sa.Integer(),
        type_=sa.Float(),
        server_default="1000.0",
        existing_nullable=False,
    )


def downgrade() -> None:
    op.alter_column(
        "chats",
        "agent_daily_limit",
        existing_type=sa.Float(),
        type_=sa.Integer(),
        server_default="60",
        existing_nullable=False,
    )
    op.drop_index("idx_llm_usage_chat_quota_time", table_name="llm_usage_logs")
    op.drop_table("llm_usage_logs")
    op.drop_table("chat_llm_configs")
    op.drop_table("llm_models")
    op.drop_table("llm_providers")
    op.create_table(
        "chat_llm_configs",
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("model", sa.String(128), nullable=False),
        sa.Column("api_key_enc", sa.Text(), nullable=False),
        sa.Column("api_base", sa.String(256), nullable=False),
        sa.Column("reasoning_effort", sa.String(16), nullable=True),
        sa.Column("vision_mode", sa.String(16), nullable=True),
        sa.Column("vision_model", sa.String(128), nullable=True),
        sa.Column("vision_api_key_enc", sa.Text(), nullable=True),
        sa.Column("vision_api_base", sa.String(256), nullable=True),
        sa.Column("vision_timeout", sa.Float(), nullable=True),
        sa.Column("scorer_model", sa.String(128), nullable=True),
        sa.Column("scorer_api_key_enc", sa.Text(), nullable=True),
        sa.Column("scorer_api_base", sa.String(256), nullable=True),
        sa.Column("scorer_reasoning_effort", sa.String(16), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["chat_id"], ["chats.chat_id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("chat_id"),
    )
