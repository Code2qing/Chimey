"""Add proactive chat engagement configuration columns to chats table

Revision ID: 0005_chat_proactive
Revises: 0004_rename_is_bot_add_self
Create Date: 2026-09-23 00:00:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0005_chat_proactive"
down_revision: str | None = "0004_rename_is_bot_add_self"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "chats",
        sa.Column(
            "proactive_enabled",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )
    op.add_column(
        "chats",
        sa.Column(
            "proactive_mode",
            sa.String(length=32),
            server_default=sa.text("'all'"),
            nullable=False,
        ),
    )
    op.add_column(
        "chats",
        sa.Column(
            "proactive_cooldown_utility",
            sa.Integer(),
            server_default=sa.text("1800"),
            nullable=False,
        ),
    )
    op.add_column(
        "chats",
        sa.Column(
            "proactive_cooldown_banter",
            sa.Integer(),
            server_default=sa.text("7200"),
            nullable=False,
        ),
    )
    op.add_column(
        "chats",
        sa.Column(
            "proactive_min_message_gap",
            sa.Integer(),
            server_default=sa.text("15"),
            nullable=False,
        ),
    )
    op.add_column(
        "chats",
        sa.Column(
            "proactive_max_daily_banter",
            sa.Integer(),
            server_default=sa.text("3"),
            nullable=False,
        ),
    )
    op.add_column(
        "chats",
        sa.Column(
            "proactive_quiet_hours",
            sa.String(length=32),
            server_default=sa.text("'01:00-08:00'"),
            nullable=True,
        ),
    )
    op.add_column(
        "chats",
        sa.Column(
            "proactive_negative_feedback_count",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("chats", "proactive_negative_feedback_count")
    op.drop_column("chats", "proactive_quiet_hours")
    op.drop_column("chats", "proactive_max_daily_banter")
    op.drop_column("chats", "proactive_min_message_gap")
    op.drop_column("chats", "proactive_cooldown_banter")
    op.drop_column("chats", "proactive_cooldown_utility")
    op.drop_column("chats", "proactive_mode")
    op.drop_column("chats", "proactive_enabled")
