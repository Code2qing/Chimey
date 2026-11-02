"""Add per-chat daily question count backstop column to chats table

Revision ID: 0012_chat_daily_question_limit
Revises: 0011_llm_provider_and_usage
Create Date: 2026-11-03 03:35:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0012_chat_daily_question_limit"
down_revision: str | None = "0011_llm_provider_and_usage"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "chats",
        sa.Column(
            "agent_daily_question_limit",
            sa.Integer(),
            server_default=sa.text("200"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("chats", "agent_daily_question_limit")
