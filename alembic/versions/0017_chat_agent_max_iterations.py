"""Add per-group nullable agent_max_iterations column on chats

Revision ID: 0017_chat_agent_max_iterations
Revises: 0016_system_configs_radar
Create Date: 2026-12-12 08:45:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0017_chat_agent_max_iterations"
down_revision: str | None = "0016_system_configs_radar"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "chats",
        sa.Column("agent_max_iterations", sa.Integer(), nullable=True),
    )
    op.create_check_constraint(
        "ck_chats_agent_max_iterations_range",
        "chats",
        "agent_max_iterations IS NULL OR (agent_max_iterations >= 1 AND agent_max_iterations <= 20)",
    )


def downgrade() -> None:
    op.drop_constraint("ck_chats_agent_max_iterations_range", "chats", type_="check")
    op.drop_column("chats", "agent_max_iterations")
