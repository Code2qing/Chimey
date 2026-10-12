"""Add per-chat user rate limit columns to chats table

Revision ID: 0009_chat_agent_user_rate_limit
Revises: 0008_chat_llm_config_scorer
Create Date: 2026-10-12 10:00:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0009_chat_agent_user_rate_limit"
down_revision: str | None = "0008_chat_llm_config_scorer"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "chats",
        sa.Column(
            "agent_user_rate_limit_count",
            sa.Integer(),
            server_default=sa.text("5"),
            nullable=False,
        ),
    )
    op.add_column(
        "chats",
        sa.Column(
            "agent_user_rate_limit_window",
            sa.Integer(),
            server_default=sa.text("600"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("chats", "agent_user_rate_limit_window")
    op.drop_column("chats", "agent_user_rate_limit_count")
