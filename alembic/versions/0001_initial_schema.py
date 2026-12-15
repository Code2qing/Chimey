"""Initial full schema for PostgreSQL 18 (pgvector, pg_textsearch BM25, pg_bigm, multi-protocol LLM, TTS, Personas, GlobalConfig)

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-12-16 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from pgvector.sqlalchemy import Vector
from sqlalchemy.dialects import postgresql

from alembic import op
from src.config import settings
from src.db.search_constants import (
    BIGM_MESSAGES_INDEX_NAME,
    BM25_CHUNKS_INDEX_NAME,
    BM25_TEXT_CONFIG,
)

# revision identifiers, used by Alembic.
revision: str = "0001_initial_schema"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _create_user_and_tts_tables() -> None:
    op.create_table(
        "users",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("current_full_name", sa.String(length=128), nullable=False),
        sa.Column("current_username", sa.String(length=64), nullable=True),
        sa.Column("historical_names", postgresql.JSONB(astext_type=sa.Text()), server_default="[]", nullable=False),
        sa.Column("historical_usernames", postgresql.JSONB(astext_type=sa.Text()), server_default="[]", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("user_id"),
    )
    op.create_index("idx_users_current_full_name", "users", ["current_full_name"])
    op.create_index("idx_users_current_username", "users", ["current_username"])
    op.create_index("idx_users_historical_names_gin", "users", ["historical_names"], postgresql_using="gin")
    op.create_index("idx_users_historical_usernames_gin", "users", ["historical_usernames"], postgresql_using="gin")

    op.create_table(
        "tts_providers",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("protocol", sa.String(length=32), server_default="openai_compat", nullable=False),
        sa.Column("api_base", sa.String(length=256), nullable=False),
        sa.Column("api_key_enc", sa.Text(), nullable=False),
        sa.Column("extra_headers", postgresql.JSONB(astext_type=sa.Text()), server_default="{}", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("name"),
    )

    op.create_table(
        "tts_voices",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("provider_id", sa.Integer(), nullable=False),
        sa.Column("display_name", sa.String(length=128), nullable=False),
        sa.Column("model_key", sa.String(length=128), nullable=False),
        sa.Column("voice_id", sa.String(length=128), server_default="", nullable=False),
        sa.Column("emotion_syntax", sa.String(length=32), server_default="fish_s3", nullable=False),
        sa.Column("speed", sa.Float(), server_default="1.0", nullable=False),
        sa.Column("response_format", sa.String(length=16), server_default="opus", nullable=False),
        sa.Column("price_per_m_bytes", sa.Float(), server_default="0.0", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("speed > 0", name="ck_tts_voices_speed_positive"),
        sa.CheckConstraint("price_per_m_bytes >= 0", name="ck_tts_voices_price_non_negative"),
        sa.ForeignKeyConstraint(["provider_id"], ["tts_providers.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("idx_tts_voices_provider_id", "tts_voices", ["provider_id"])


def _create_persona_and_chat_tables() -> None:
    op.create_table(
        "persona_presets",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("description", sa.String(length=256), nullable=True),
        sa.Column("prompt", sa.Text(), nullable=False),
        sa.Column("tts_voice_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("length(trim(prompt)) > 0", name="ck_persona_presets_prompt_non_empty"),
        sa.ForeignKeyConstraint(["tts_voice_id"], ["tts_voices.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("name"),
    )
    op.create_index("idx_persona_presets_tts_voice_id", "persona_presets", ["tts_voice_id"])

    op.create_table(
        "chats",
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("bot_id", sa.BigInteger(), nullable=True),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("system_prompt", sa.Text(), nullable=True),
        sa.Column("persona_preset_id", sa.Integer(), nullable=True),
        sa.Column("timezone", sa.String(length=64), server_default="Asia/Shanghai", nullable=False),
        sa.Column("ingestion_source", sa.String(length=16), server_default="bot", nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("agent_max_concurrency", sa.Integer(), server_default="2", nullable=False),
        sa.Column("agent_daily_limit", sa.Float(), server_default="1000.0", nullable=False),
        sa.Column("agent_daily_question_limit", sa.Integer(), server_default="200", nullable=False),
        sa.Column("agent_user_rate_limit_count", sa.Integer(), server_default="5", nullable=False),
        sa.Column("agent_user_rate_limit_window", sa.Integer(), server_default="600", nullable=False),
        sa.Column("agent_max_iterations", sa.Integer(), nullable=True),
        sa.Column("proactive_enabled", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("proactive_mode", sa.String(length=32), server_default="all", nullable=False),
        sa.Column("proactive_cooldown_utility", sa.Integer(), server_default="1800", nullable=False),
        sa.Column("proactive_cooldown_banter", sa.Integer(), server_default="7200", nullable=False),
        sa.Column("proactive_min_message_gap", sa.Integer(), server_default="20", nullable=False),
        sa.Column("proactive_max_daily_banter", sa.Integer(), server_default="3", nullable=False),
        sa.Column("proactive_velocity_window_seconds", sa.Integer(), server_default="120", nullable=False),
        sa.Column("proactive_velocity_msg_threshold", sa.Integer(), server_default="20", nullable=False),
        sa.Column("proactive_velocity_user_threshold", sa.Integer(), server_default="3", nullable=False),
        sa.Column("proactive_utility_delay_seconds", sa.Float(), server_default="60.0", nullable=False),
        sa.Column("proactive_banter_delay_seconds", sa.Float(), server_default="10.0", nullable=False),
        sa.Column("proactive_quiet_hours", sa.String(length=32), server_default="01:00-08:00", nullable=True),
        sa.Column("proactive_negative_feedback_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "agent_max_iterations IS NULL OR (agent_max_iterations >= 1 AND agent_max_iterations <= 20)",
            name="ck_chats_agent_max_iterations_range",
        ),
        sa.CheckConstraint("proactive_velocity_window_seconds >= 10", name="ck_chats_proactive_velocity_window_min"),
        sa.CheckConstraint("proactive_velocity_msg_threshold >= 1", name="ck_chats_proactive_velocity_msg_min"),
        sa.CheckConstraint("proactive_velocity_user_threshold >= 1", name="ck_chats_proactive_velocity_user_min"),
        sa.CheckConstraint("proactive_utility_delay_seconds >= 0", name="ck_chats_proactive_utility_delay_non_neg"),
        sa.CheckConstraint("proactive_banter_delay_seconds >= 0", name="ck_chats_proactive_banter_delay_non_neg"),
        sa.ForeignKeyConstraint(["persona_preset_id"], ["persona_presets.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("chat_id"),
    )
    op.create_index("idx_chats_bot_id", "chats", ["bot_id"])
    op.create_index("idx_chats_persona_preset_id", "chats", ["persona_preset_id"])

    op.create_table(
        "chat_tts_configs",
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("voice_id", sa.Integer(), nullable=True),
        sa.Column("auto_max_chars", sa.Integer(), nullable=True),
        sa.Column("explicit_max_chars", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("auto_max_chars IS NULL OR auto_max_chars >= 0", name="ck_chat_tts_configs_auto_max_non_negative"),
        sa.CheckConstraint("explicit_max_chars IS NULL OR explicit_max_chars >= 1", name="ck_chat_tts_configs_explicit_max_positive"),
        sa.ForeignKeyConstraint(["voice_id"], ["tts_voices.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("chat_id"),
    )

    op.create_table(
        "system_configs",
        sa.Column("key", sa.String(length=64), nullable=False),
        sa.Column("value", sa.Text(), nullable=True),
        sa.Column("is_secret", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("key"),
    )


def _create_llm_tables() -> None:
    op.create_table(
        "llm_providers",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("protocol", sa.String(length=32), server_default="openai_compat", nullable=False),
        sa.Column("api_base", sa.String(length=256), nullable=False),
        sa.Column("api_key_enc", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("name"),
    )

    op.create_table(
        "llm_models",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("provider_id", sa.Integer(), nullable=False),
        sa.Column("model_key", sa.String(length=128), nullable=False),
        sa.Column("display_name", sa.String(length=128), nullable=False),
        sa.Column("supports_vision", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("supports_reasoning", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("input_price_per_m", sa.Float(), server_default="0.0", nullable=False),
        sa.Column("cached_input_price_per_m", sa.Float(), nullable=True),
        sa.Column("output_price_per_m", sa.Float(), server_default="0.0", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["provider_id"], ["llm_providers.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("provider_id", "model_key", name="uq_llm_models_provider_key"),
    )

    op.create_table(
        "chat_llm_configs",
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("main_model_id", sa.Integer(), nullable=True),
        sa.Column("main_reasoning_effort", sa.String(length=16), nullable=True),
        sa.Column("scorer_model_id", sa.Integer(), nullable=True),
        sa.Column("scorer_reasoning_effort", sa.String(length=16), nullable=True),
        sa.Column("vision_model_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["main_model_id"], ["llm_models.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["scorer_model_id"], ["llm_models.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["vision_model_id"], ["llm_models.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("chat_id"),
    )

    op.create_table(
        "llm_usage_logs",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=True),
        sa.Column("message_id", sa.BigInteger(), nullable=True),
        sa.Column("scene", sa.String(length=32), nullable=False),
        sa.Column("counts_toward_quota", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("provider_name", sa.String(length=64), nullable=False),
        sa.Column("model_key", sa.String(length=128), nullable=False),
        sa.Column("prompt_tokens", sa.Integer(), server_default="0", nullable=False),
        sa.Column("cached_tokens", sa.Integer(), server_default="0", nullable=False),
        sa.Column("completion_tokens", sa.Integer(), server_default="0", nullable=False),
        sa.Column("credits_cost", sa.Float(), server_default="0.0", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "idx_llm_usage_chat_quota_time",
        "llm_usage_logs",
        ["chat_id", "counts_toward_quota", "created_at"],
    )


def _create_message_and_chunk_tables() -> None:
    op.create_table(
        "messages",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("message_id", sa.BigInteger(), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("username", sa.String(length=64), nullable=True),
        sa.Column("full_name", sa.String(length=128), nullable=False),
        sa.Column("reply_to_message_id", sa.BigInteger(), nullable=True),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("media_type", sa.String(length=32), server_default="text", nullable=False),
        sa.Column("media_meta", postgresql.JSONB(astext_type=sa.Text()), server_default="{}", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("is_bot", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("is_self", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("chunked", sa.Boolean(), server_default="false", nullable=False),
        sa.ForeignKeyConstraint(["chat_id"], ["chats.chat_id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("chat_id", "message_id", name="uq_chat_message"),
    )
    op.create_index("idx_messages_chat_created_user", "messages", ["chat_id", "created_at", "full_name"])
    op.create_index("idx_messages_chat_user_id", "messages", ["chat_id", "user_id"])
    op.create_index("idx_messages_reply", "messages", ["chat_id", "reply_to_message_id"])
    op.create_index("idx_messages_media_type", "messages", ["chat_id", "media_type"])
    op.create_index(
        "idx_messages_unchunked_chat_created",
        "messages",
        ["chat_id", "created_at"],
        postgresql_where=sa.text("chunked IS FALSE"),
    )
    op.execute(
        f"CREATE INDEX IF NOT EXISTS {BIGM_MESSAGES_INDEX_NAME} "
        "ON messages USING gin (chat_id, lower(text) gin_bigm_ops);"
    )

    op.create_table(
        "dialogue_chunks",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("raw_content", sa.Text(), nullable=False),
        sa.Column("search_text", sa.Text(), server_default="", nullable=False),
        sa.Column("start_message_id", sa.BigInteger(), nullable=False),
        sa.Column("end_message_id", sa.BigInteger(), nullable=False),
        sa.Column("start_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("end_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("embedding", Vector(settings.EMBEDDING_DIMENSIONS), nullable=True),
        sa.Column(
            "participant_user_ids",
            postgresql.ARRAY(sa.BigInteger()),
            server_default="{}",
            nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["chat_id"], ["chats.chat_id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "idx_chunks_embedding",
        "dialogue_chunks",
        ["embedding"],
        postgresql_using="hnsw",
        postgresql_with={"m": 16, "ef_construction": 64},
        postgresql_ops={"embedding": "vector_cosine_ops"},
    )
    op.create_index("idx_chunks_chat_time", "dialogue_chunks", ["chat_id", "start_time", "end_time"])
    op.create_index(
        "idx_chunks_unembedded_end_time",
        "dialogue_chunks",
        [sa.text("end_time DESC"), sa.text("id DESC")],
        postgresql_where=sa.text("embedding IS NULL"),
    )
    op.create_index("idx_chunks_participants_gin", "dialogue_chunks", ["participant_user_ids"], postgresql_using="gin")
    op.execute(
        f"CREATE INDEX IF NOT EXISTS {BM25_CHUNKS_INDEX_NAME} "
        f"ON dialogue_chunks USING bm25 (search_text) WITH (text_config = '{BM25_TEXT_CONFIG}');"
    )


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector;")
    op.execute("CREATE EXTENSION IF NOT EXISTS btree_gin;")
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_textsearch;")
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_bigm;")

    _create_user_and_tts_tables()
    _create_persona_and_chat_tables()
    _create_llm_tables()
    _create_message_and_chunk_tables()


def downgrade() -> None:
    op.drop_table("dialogue_chunks")
    op.drop_table("messages")
    op.drop_table("llm_usage_logs")
    op.drop_table("chat_llm_configs")
    op.drop_table("llm_models")
    op.drop_table("llm_providers")
    op.drop_table("system_configs")
    op.drop_table("chat_tts_configs")
    op.drop_table("chats")
    op.drop_table("persona_presets")
    op.drop_table("tts_voices")
    op.drop_table("tts_providers")
    op.drop_table("users")
