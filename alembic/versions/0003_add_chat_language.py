"""Add optional per-chat language override column to chats table.

Revision ID: 0003_add_chat_language
Revises: 0002_mcp_oauth_tables
Create Date: 2026-12-24 15:30:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0003_add_chat_language"
down_revision: str | None = "0002_mcp_oauth_tables"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("chats", sa.Column("language", sa.String(length=16), nullable=True))


def downgrade() -> None:
    op.drop_column("chats", "language")
