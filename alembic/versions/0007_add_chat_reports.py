"""Add chat_report_configs table for scheduled zero-cost daily/weekly/monthly report cards.

Revision ID: 0007_add_chat_reports
Revises: 0006_add_user_memory
Create Date: 2026-12-27 05:10:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0007_add_chat_reports"
down_revision: str | None = "0006_add_user_memory"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "chat_report_configs",
        sa.Column(
            "chat_id",
            sa.BigInteger(),
            sa.ForeignKey("chats.chat_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "daily_enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")
        ),
        sa.Column(
            "weekly_enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")
        ),
        sa.Column(
            "monthly_enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")
        ),
        sa.Column(
            "min_messages", sa.Integer(), nullable=False, server_default="10"
        ),
        sa.Column("last_daily_period", sa.String(length=16), nullable=True),
        sa.Column("last_weekly_period", sa.String(length=16), nullable=True),
        sa.Column("last_monthly_period", sa.String(length=16), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "min_messages >= 1 AND min_messages <= 10000",
            name="ck_chat_report_configs_min_messages_range",
        ),
    )


def downgrade() -> None:
    op.drop_table("chat_report_configs")
