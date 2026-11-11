"""Create bot_accounts table and add bot_id to chats table

Revision ID: 0013_multi_bot_accounts
Revises: 0012_chat_daily_question_limit
Create Date: 2026-11-11 16:55:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0013_multi_bot_accounts"
down_revision: str | None = "0012_chat_daily_question_limit"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "bot_accounts",
        sa.Column("bot_id", sa.BigInteger(), primary_key=True),
        sa.Column("token_enc", sa.Text(), nullable=False),
        sa.Column("username", sa.String(64), nullable=False),
        sa.Column("display_name", sa.String(128), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("is_default", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )
    op.create_index("idx_bot_accounts_username", "bot_accounts", ["username"])
    op.create_index("idx_bot_accounts_active", "bot_accounts", ["is_active"])

    op.add_column(
        "chats",
        sa.Column("bot_id", sa.BigInteger(), nullable=True),
    )
    op.create_foreign_key(
        "fk_chats_bot_id_bot_accounts",
        "chats",
        "bot_accounts",
        ["bot_id"],
        ["bot_id"],
        ondelete="SET NULL",
    )
    op.create_index("idx_chats_bot_id", "chats", ["bot_id"])


def downgrade() -> None:
    op.drop_index("idx_chats_bot_id", table_name="chats")
    op.drop_constraint("fk_chats_bot_id_bot_accounts", "chats", type_="foreignkey")
    op.drop_column("chats", "bot_id")
    op.drop_index("idx_bot_accounts_active", table_name="bot_accounts")
    op.drop_index("idx_bot_accounts_username", table_name="bot_accounts")
    op.drop_table("bot_accounts")
