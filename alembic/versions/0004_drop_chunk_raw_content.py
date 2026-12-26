"""Drop redundant raw_content column from dialogue_chunks table.

Revision ID: 0004_drop_chunk_raw_content
Revises: 0003_add_chat_language
Create Date: 2026-12-26 23:55:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0004_drop_chunk_raw_content"
down_revision: str | None = "0003_add_chat_language"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_column("dialogue_chunks", "raw_content")


def downgrade() -> None:
    op.add_column(
        "dialogue_chunks",
        sa.Column("raw_content", sa.Text(), nullable=False, server_default=""),
    )
    op.alter_column("dialogue_chunks", "raw_content", server_default=None)
