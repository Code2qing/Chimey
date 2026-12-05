"""Add TTS providers, voices, chat TTS configs, and persona preset default voice

Revision ID: 0015_tts_support
Revises: 0014_persona_presets
Create Date: 2026-12-05 20:20:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0015_tts_support"
down_revision: str | None = "0014_persona_presets"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "tts_providers",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("name", sa.String(64), nullable=False, unique=True),
        sa.Column("protocol", sa.String(32), nullable=False, server_default="openai_compat"),
        sa.Column("api_base", sa.String(256), nullable=False),
        sa.Column("api_key_enc", sa.Text(), nullable=False),
        sa.Column(
            "extra_headers",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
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

    op.create_table(
        "tts_voices",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("provider_id", sa.Integer(), nullable=False),
        sa.Column("display_name", sa.String(128), nullable=False),
        sa.Column("model_key", sa.String(128), nullable=False),
        sa.Column("voice_id", sa.String(128), nullable=False, server_default=""),
        sa.Column("emotion_syntax", sa.String(32), nullable=False, server_default="fish_s3"),
        sa.Column("speed", sa.Float(), nullable=False, server_default="1.0"),
        sa.Column("response_format", sa.String(16), nullable=False, server_default="opus"),
        sa.Column("price_per_m_bytes", sa.Float(), nullable=False, server_default="0.0"),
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
        sa.ForeignKeyConstraint(
            ["provider_id"],
            ["tts_providers.id"],
            name="fk_tts_voices_provider_id_tts_providers",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("speed > 0", name="ck_tts_voices_speed_positive"),
        sa.CheckConstraint("price_per_m_bytes >= 0", name="ck_tts_voices_price_non_negative"),
    )
    op.create_index("idx_tts_voices_provider_id", "tts_voices", ["provider_id"])

    op.create_table(
        "chat_tts_configs",
        sa.Column("chat_id", sa.BigInteger(), primary_key=True),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("voice_id", sa.Integer(), nullable=True),
        sa.Column("auto_max_chars", sa.Integer(), nullable=True),
        sa.Column("explicit_max_chars", sa.Integer(), nullable=True),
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
        sa.ForeignKeyConstraint(
            ["voice_id"],
            ["tts_voices.id"],
            name="fk_chat_tts_configs_voice_id_tts_voices",
            ondelete="SET NULL",
        ),
        sa.CheckConstraint(
            "auto_max_chars IS NULL OR auto_max_chars >= 0",
            name="ck_chat_tts_configs_auto_max_non_negative",
        ),
        sa.CheckConstraint(
            "explicit_max_chars IS NULL OR explicit_max_chars >= 1",
            name="ck_chat_tts_configs_explicit_max_positive",
        ),
    )

    op.add_column(
        "persona_presets",
        sa.Column("tts_voice_id", sa.Integer(), nullable=True),
    )
    op.create_foreign_key(
        "fk_persona_presets_tts_voice_id_tts_voices",
        "persona_presets",
        "tts_voices",
        ["tts_voice_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index("idx_persona_presets_tts_voice_id", "persona_presets", ["tts_voice_id"])


def downgrade() -> None:
    op.drop_index("idx_persona_presets_tts_voice_id", table_name="persona_presets")
    op.drop_constraint(
        "fk_persona_presets_tts_voice_id_tts_voices",
        "persona_presets",
        type_="foreignkey",
    )
    op.drop_column("persona_presets", "tts_voice_id")
    op.drop_table("chat_tts_configs")
    op.drop_index("idx_tts_voices_provider_id", table_name="tts_voices")
    op.drop_table("tts_voices")
    op.drop_table("tts_providers")
