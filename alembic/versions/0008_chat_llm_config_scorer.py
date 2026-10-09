"""Add per-chat scorer (proactive decision model) columns to chat_llm_configs

Revision ID: 0008_chat_llm_config_scorer
Revises: 0007_chat_llm_config
Create Date: 2026-10-10 06:45:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0008_chat_llm_config_scorer"
down_revision: str | None = "0007_chat_llm_config"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "chat_llm_configs", sa.Column("scorer_model", sa.String(128), nullable=True)
    )
    op.add_column(
        "chat_llm_configs", sa.Column("scorer_api_key_enc", sa.Text(), nullable=True)
    )
    op.add_column(
        "chat_llm_configs",
        sa.Column("scorer_api_base", sa.String(256), nullable=True),
    )
    op.add_column(
        "chat_llm_configs",
        sa.Column("scorer_reasoning_effort", sa.String(16), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("chat_llm_configs", "scorer_reasoning_effort")
    op.drop_column("chat_llm_configs", "scorer_api_base")
    op.drop_column("chat_llm_configs", "scorer_api_key_enc")
    op.drop_column("chat_llm_configs", "scorer_model")
