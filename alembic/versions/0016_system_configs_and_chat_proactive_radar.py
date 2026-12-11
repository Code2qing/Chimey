"""Add system_configs table and per-group proactive velocity/delay columns on chats

Revision ID: 0016_system_configs_radar
Revises: 0015_tts_support
Create Date: 2026-12-12 03:10:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0016_system_configs_radar"
down_revision: str | None = "0015_tts_support"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "system_configs",
        sa.Column("key", sa.String(64), primary_key=True),
        sa.Column("value", sa.Text(), nullable=True),
        sa.Column("is_secret", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )

    op.add_column(
        "chats",
        sa.Column(
            "proactive_velocity_window_seconds",
            sa.Integer(),
            nullable=False,
            server_default="120",
        ),
    )
    op.add_column(
        "chats",
        sa.Column(
            "proactive_velocity_msg_threshold",
            sa.Integer(),
            nullable=False,
            server_default="20",
        ),
    )
    op.add_column(
        "chats",
        sa.Column(
            "proactive_velocity_user_threshold",
            sa.Integer(),
            nullable=False,
            server_default="3",
        ),
    )
    op.add_column(
        "chats",
        sa.Column(
            "proactive_utility_delay_seconds",
            sa.Float(),
            nullable=False,
            server_default="60.0",
        ),
    )
    op.add_column(
        "chats",
        sa.Column(
            "proactive_banter_delay_seconds",
            sa.Float(),
            nullable=False,
            server_default="10.0",
        ),
    )

    op.create_check_constraint(
        "ck_chats_proactive_velocity_window_min",
        "chats",
        "proactive_velocity_window_seconds >= 10",
    )
    op.create_check_constraint(
        "ck_chats_proactive_velocity_msg_min",
        "chats",
        "proactive_velocity_msg_threshold >= 1",
    )
    op.create_check_constraint(
        "ck_chats_proactive_velocity_user_min",
        "chats",
        "proactive_velocity_user_threshold >= 1",
    )
    op.create_check_constraint(
        "ck_chats_proactive_utility_delay_non_neg",
        "chats",
        "proactive_utility_delay_seconds >= 0",
    )
    op.create_check_constraint(
        "ck_chats_proactive_banter_delay_non_neg",
        "chats",
        "proactive_banter_delay_seconds >= 0",
    )


def downgrade() -> None:
    op.drop_constraint("ck_chats_proactive_banter_delay_non_neg", "chats", type_="check")
    op.drop_constraint("ck_chats_proactive_utility_delay_non_neg", "chats", type_="check")
    op.drop_constraint("ck_chats_proactive_velocity_user_min", "chats", type_="check")
    op.drop_constraint("ck_chats_proactive_velocity_msg_min", "chats", type_="check")
    op.drop_constraint("ck_chats_proactive_velocity_window_min", "chats", type_="check")
    op.drop_column("chats", "proactive_banter_delay_seconds")
    op.drop_column("chats", "proactive_utility_delay_seconds")
    op.drop_column("chats", "proactive_velocity_user_threshold")
    op.drop_column("chats", "proactive_velocity_msg_threshold")
    op.drop_column("chats", "proactive_velocity_window_seconds")
    op.drop_table("system_configs")
