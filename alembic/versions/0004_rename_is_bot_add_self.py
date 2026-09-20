"""Rename is_bot_reply to is_bot and add is_self column to messages

Revision ID: 0004_rename_is_bot_add_self
Revises: 0003_chat_is_active_false
Create Date: 2026-09-18 00:00:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0004_rename_is_bot_add_self"
down_revision: str | None = "0003_chat_is_active_false"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.alter_column("messages", "is_bot_reply", new_column_name="is_bot")
    op.add_column(
        "messages",
        sa.Column("is_self", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("messages", "is_self")
    op.alter_column("messages", "is_bot", new_column_name="is_bot_reply")
