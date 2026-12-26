"""Add user memory, user memory settings, chat memory cursors, and group memory tables.

Revision ID: 0006_add_user_memory
Revises: 0005_optimize_indexes
Create Date: 2026-12-27 03:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0006_add_user_memory"
down_revision: str | None = "0005_optimize_indexes"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _add_chat_and_llm_columns() -> None:
    op.add_column(
        "chats",
        sa.Column("user_memory_mode", sa.String(length=20), nullable=False, server_default="off"),
    )
    op.add_column(
        "chats",
        sa.Column("user_memory_max_items", sa.Integer(), nullable=False, server_default="30"),
    )
    op.add_column(
        "chats",
        sa.Column(
            "user_memory_daily_extract_limit", sa.Integer(), nullable=False, server_default="20"
        ),
    )
    op.create_check_constraint(
        "ck_chats_user_memory_mode",
        "chats",
        "user_memory_mode IN ('off', 'explicit_only', 'interactive', 'auto_background')",
    )
    op.create_check_constraint(
        "ck_chats_user_memory_max_items_range",
        "chats",
        "user_memory_max_items >= 5 AND user_memory_max_items <= 60",
    )
    op.create_check_constraint(
        "ck_chats_user_memory_daily_extract_non_neg",
        "chats",
        "user_memory_daily_extract_limit >= 0",
    )
    op.add_column(
        "chat_llm_configs",
        sa.Column(
            "memory_model_id",
            sa.Integer(),
            sa.ForeignKey("llm_models.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )


def _create_user_memories_table() -> None:
    op.create_table(
        "user_memories",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column(
            "chat_id",
            sa.BigInteger(),
            sa.ForeignKey("chats.chat_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("category", sa.String(length=16), nullable=False),
        sa.Column("content", sa.String(length=200), nullable=False),
        sa.Column("source_type", sa.String(length=16), nullable=False, server_default="inferred"),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="active"),
        sa.Column("confidence", sa.Float(), nullable=False, server_default="1.0"),
        sa.Column("source_message_id", sa.BigInteger(), nullable=True),
        sa.Column("source_message_time", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "last_confirmed_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint(
            "category IN ('preference', 'profile', 'fact', 'status')",
            name="ck_user_memories_category",
        ),
        sa.CheckConstraint(
            "source_type IN ('explicit', 'inferred')",
            name="ck_user_memories_source_type",
        ),
        sa.CheckConstraint(
            "status IN ('active', 'superseded', 'expired', 'deleted')",
            name="ck_user_memories_status",
        ),
        sa.CheckConstraint(
            "confidence >= 0.0 AND confidence <= 1.0",
            name="ck_user_memories_confidence_range",
        ),
        sa.CheckConstraint(
            "length(trim(content)) > 0",
            name="ck_user_memories_content_non_empty",
        ),
    )
    op.create_index(
        "idx_user_memories_chat_user_active",
        "user_memories",
        ["chat_id", "user_id", "category", sa.text("updated_at DESC")],
        postgresql_where=sa.text("status = 'active'"),
    )
    op.create_index(
        "idx_user_memories_chat_source_msg",
        "user_memories",
        ["chat_id", "source_message_id"],
        postgresql_where=sa.text("source_message_id IS NOT NULL"),
    )
    op.create_index(
        "idx_user_memories_expires_at",
        "user_memories",
        ["expires_at"],
        postgresql_where=sa.text("status = 'active' AND expires_at IS NOT NULL"),
    )


def _create_settings_and_cursor_tables() -> None:
    op.create_table(
        "user_memory_settings",
        sa.Column(
            "chat_id",
            sa.BigInteger(),
            sa.ForeignKey("chats.chat_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("user_id", sa.BigInteger(), primary_key=True),
        sa.Column(
            "memory_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")
        ),
        sa.Column(
            "auto_extract_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_table(
        "chat_memory_cursors",
        sa.Column(
            "chat_id",
            sa.BigInteger(),
            sa.ForeignKey("chats.chat_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "last_processed_chunk_id", sa.BigInteger(), nullable=False, server_default="0"
        ),
        sa.Column("last_run_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("daily_extract_runs", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("daily_reset_date", sa.String(length=16), nullable=True),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )


def _create_group_memories_table() -> None:
    op.create_table(
        "group_memories",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column(
            "chat_id",
            sa.BigInteger(),
            sa.ForeignKey("chats.chat_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("category", sa.String(length=16), nullable=False, server_default="context"),
        sa.Column("content", sa.String(length=300), nullable=False),
        sa.Column("created_by_user_id", sa.BigInteger(), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="active"),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint(
            "category IN ('lore', 'rule', 'context')",
            name="ck_group_memories_category",
        ),
        sa.CheckConstraint(
            "status IN ('active', 'deleted')",
            name="ck_group_memories_status",
        ),
        sa.CheckConstraint(
            "length(trim(content)) > 0",
            name="ck_group_memories_content_non_empty",
        ),
    )
    op.create_index(
        "idx_group_memories_chat_active",
        "group_memories",
        ["chat_id", sa.text("updated_at DESC")],
        postgresql_where=sa.text("status = 'active'"),
    )


def upgrade() -> None:
    _add_chat_and_llm_columns()
    _create_user_memories_table()
    _create_settings_and_cursor_tables()
    _create_group_memories_table()


def downgrade() -> None:
    op.drop_index("idx_group_memories_chat_active", table_name="group_memories")
    op.drop_table("group_memories")
    op.drop_table("chat_memory_cursors")
    op.drop_table("user_memory_settings")
    op.drop_index("idx_user_memories_expires_at", table_name="user_memories")
    op.drop_index("idx_user_memories_chat_source_msg", table_name="user_memories")
    op.drop_index("idx_user_memories_chat_user_active", table_name="user_memories")
    op.drop_table("user_memories")

    op.drop_column("chat_llm_configs", "memory_model_id")
    op.drop_constraint("ck_chats_user_memory_daily_extract_non_neg", "chats", type_="check")
    op.drop_constraint("ck_chats_user_memory_max_items_range", "chats", type_="check")
    op.drop_constraint("ck_chats_user_memory_mode", "chats", type_="check")
    op.drop_column("chats", "user_memory_daily_extract_limit")
    op.drop_column("chats", "user_memory_max_items")
    op.drop_column("chats", "user_memory_mode")
