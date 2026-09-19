"""Set default is_active to false on chats

Revision ID: 0003_chat_is_active_false
Revises: 0002_user_entity_resolution
Create Date: 2026-09-18 00:00:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0003_chat_is_active_false"
down_revision: str | None = "0002_user_entity_resolution"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.alter_column("chats", "is_active", server_default=sa.text("false"))


def downgrade() -> None:
    op.alter_column("chats", "is_active", server_default=sa.text("true"))
