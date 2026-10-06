"""Add agent Q&A flow-control columns to chats table

Revision ID: 0006_chat_agent_flow_control
Revises: 0005_chat_proactive
Create Date: 2026-10-06 15:20:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0006_chat_agent_flow_control"
down_revision: str | None = "0005_chat_proactive"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "chats",
        sa.Column(
            "agent_max_concurrency",
            sa.Integer(),
            server_default=sa.text("2"),
            nullable=False,
        ),
    )
    op.add_column(
        "chats",
        sa.Column(
            "agent_daily_limit",
            sa.Integer(),
            server_default=sa.text("60"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("chats", "agent_daily_limit")
    op.drop_column("chats", "agent_max_concurrency")
