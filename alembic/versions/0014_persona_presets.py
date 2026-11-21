"""Create persona_presets table and add persona_preset_id to chats table

Revision ID: 0014_persona_presets
Revises: 0013_multi_bot_accounts
Create Date: 2026-11-21 04:30:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0014_persona_presets"
down_revision: str | None = "0013_multi_bot_accounts"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "persona_presets",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("name", sa.String(64), nullable=False, unique=True),
        sa.Column("description", sa.String(256), nullable=True),
        sa.Column("prompt", sa.Text(), nullable=False),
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
        sa.CheckConstraint(
            "length(trim(prompt)) > 0",
            name="ck_persona_presets_prompt_non_empty",
        ),
    )

    op.add_column(
        "chats",
        sa.Column("persona_preset_id", sa.Integer(), nullable=True),
    )
    op.create_foreign_key(
        "fk_chats_persona_preset_id_persona_presets",
        "chats",
        "persona_presets",
        ["persona_preset_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index("idx_chats_persona_preset_id", "chats", ["persona_preset_id"])


def downgrade() -> None:
    op.drop_index("idx_chats_persona_preset_id", table_name="chats")
    op.drop_constraint(
        "fk_chats_persona_preset_id_persona_presets", "chats", type_="foreignkey"
    )
    op.drop_column("chats", "persona_preset_id")
    op.drop_table("persona_presets")
