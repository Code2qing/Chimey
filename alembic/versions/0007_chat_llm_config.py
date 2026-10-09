"""Add per-chat LLM config table (chat_llm_configs)

Revision ID: 0007_chat_llm_config
Revises: 0006_chat_agent_flow_control
Create Date: 2026-10-10 06:20:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0007_chat_llm_config"
down_revision: str | None = "0006_chat_agent_flow_control"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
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


def downgrade() -> None:
    op.drop_table("chat_llm_configs")
