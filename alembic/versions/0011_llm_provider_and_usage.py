"""Add llm_providers, llm_models, llm_usage_logs and migrate chat_llm_configs

Revision ID: 0011_llm_provider_and_usage
Revises: 0010_btree_gin_trgm_indexes
Create Date: 2026-11-02 23:45:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic. (length <= 32 chars)
revision: str = "0011_llm_provider_and_usage"
down_revision: str | None = "0010_btree_gin_trgm_indexes"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _get_or_create_migrated_model(
    conn: sa.Connection,
    provider_cache: dict[tuple[str, str], int],
    model_cache: dict[tuple[int, str], int],
    api_base: str | None,
    api_key_enc: str | None,
    model_key: str | None,
    supports_vision: bool,
    supports_reasoning: bool,
) -> int | None:
    """在迁移过程中按 (api_base, api_key_enc) 去重创建供应商与模型"""
    m_key = (model_key or "").strip()
    b_url = (api_base or "").strip()
    k_enc = (api_key_enc or "").strip()
    if not m_key or not b_url or not k_enc:
        return None
    prov_key = (b_url, k_enc)
    if prov_key not in provider_cache:
        idx = len(provider_cache) + 1
        res = conn.execute(
            sa.text(
                "INSERT INTO llm_providers (name, api_base, api_key_enc) "
                "VALUES (:name, :base, :key) RETURNING id"
            ),
            {"name": f"Migrated-Provider-{idx}", "base": b_url, "key": k_enc},
        )
        provider_cache[prov_key] = int(res.scalar_one())
    pid = provider_cache[prov_key]
    mdl_cache_key = (pid, m_key)
    if mdl_cache_key not in model_cache:
        res = conn.execute(
            sa.text(
                "INSERT INTO llm_models "
                "(provider_id, model_key, display_name, supports_vision, supports_reasoning) "
                "VALUES (:pid, :mkey, :dname, :vis, :rea) RETURNING id"
            ),
            {
                "pid": pid,
                "mkey": m_key,
                "dname": m_key,
                "vis": supports_vision,
                "rea": supports_reasoning,
            },
        )
        model_cache[mdl_cache_key] = int(res.scalar_one())
    else:
        mid = model_cache[mdl_cache_key]
        if supports_vision or supports_reasoning:
            conn.execute(
                sa.text(
                    "UPDATE llm_models SET "
                    "supports_vision = supports_vision OR :vis, "
                    "supports_reasoning = supports_reasoning OR :rea "
                    "WHERE id = :mid"
                ),
                {"vis": supports_vision, "rea": supports_reasoning, "mid": mid},
            )
    return model_cache[mdl_cache_key]


def _migrate_legacy_configs(conn: sa.Connection) -> None:
    """将旧版 chat_llm_configs_legacy 行无损迁移至新三层表结构"""
    rows = conn.execute(
        sa.text(
            "SELECT chat_id, model, api_key_enc, api_base, reasoning_effort, "
            "vision_mode, vision_model, vision_api_key_enc, vision_api_base, "
            "scorer_model, scorer_api_key_enc, scorer_api_base, scorer_reasoning_effort "
            "FROM chat_llm_configs_legacy"
        )
    ).mappings().all()
    provider_cache: dict[tuple[str, str], int] = {}
    model_cache: dict[tuple[int, str], int] = {}

    for r in rows:
        is_direct = (r["vision_mode"] or "").strip().lower() == "direct"
        main_id = _get_or_create_migrated_model(
            conn,
            provider_cache,
            model_cache,
            r["api_base"],
            r["api_key_enc"],
            r["model"],
            supports_vision=is_direct,
            supports_reasoning=bool(r["reasoning_effort"]),
        )
        vision_id = _get_or_create_migrated_model(
            conn,
            provider_cache,
            model_cache,
            r["vision_api_base"] or r["api_base"],
            r["vision_api_key_enc"] or r["api_key_enc"],
            r["vision_model"],
            supports_vision=True,
            supports_reasoning=False,
        )
        scorer_id = _get_or_create_migrated_model(
            conn,
            provider_cache,
            model_cache,
            r["scorer_api_base"],
            r["scorer_api_key_enc"],
            r["scorer_model"],
            supports_vision=False,
            supports_reasoning=bool(r["scorer_reasoning_effort"]),
        )
        conn.execute(
            sa.text(
                "INSERT INTO chat_llm_configs "
                "(chat_id, main_model_id, main_reasoning_effort, "
                "scorer_model_id, scorer_reasoning_effort, vision_model_id) "
                "VALUES (:cid, :mid, :meff, :sid, :seff, :vid)"
            ),
            {
                "cid": r["chat_id"],
                "mid": main_id,
                "meff": r["reasoning_effort"],
                "sid": scorer_id,
                "seff": r["scorer_reasoning_effort"],
                "vid": vision_id,
            },
        )


def _create_provider_and_model_tables() -> None:
    op.create_table(
        "llm_providers",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("name", sa.String(64), nullable=False),
        sa.Column("api_base", sa.String(256), nullable=False),
        sa.Column("api_key_enc", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("name"),
    )
    op.create_table(
        "llm_models",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("provider_id", sa.Integer(), nullable=False),
        sa.Column("model_key", sa.String(128), nullable=False),
        sa.Column("display_name", sa.String(128), nullable=False),
        sa.Column("supports_vision", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("supports_reasoning", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("input_price_per_m", sa.Float(), server_default="0.0", nullable=False),
        sa.Column("cached_input_price_per_m", sa.Float(), nullable=True),
        sa.Column("output_price_per_m", sa.Float(), server_default="0.0", nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["provider_id"], ["llm_providers.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("provider_id", "model_key", name="uq_llm_models_provider_key"),
    )


def upgrade() -> None:
    _create_provider_and_model_tables()

    op.rename_table("chat_llm_configs", "chat_llm_configs_legacy")
    op.create_table(
        "chat_llm_configs",
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("main_model_id", sa.Integer(), nullable=True),
        sa.Column("main_reasoning_effort", sa.String(16), nullable=True),
        sa.Column("scorer_model_id", sa.Integer(), nullable=True),
        sa.Column("scorer_reasoning_effort", sa.String(16), nullable=True),
        sa.Column("vision_model_id", sa.Integer(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["main_model_id"], ["llm_models.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["scorer_model_id"], ["llm_models.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["vision_model_id"], ["llm_models.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("chat_id"),
    )

    _migrate_legacy_configs(op.get_bind())
    op.drop_table("chat_llm_configs_legacy")

    op.create_table(
        "llm_usage_logs",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=True),
        sa.Column("message_id", sa.BigInteger(), nullable=True),
        sa.Column("scene", sa.String(32), nullable=False),
        sa.Column("counts_toward_quota", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("provider_name", sa.String(64), nullable=False),
        sa.Column("model_key", sa.String(128), nullable=False),
        sa.Column("prompt_tokens", sa.Integer(), server_default="0", nullable=False),
        sa.Column("cached_tokens", sa.Integer(), server_default="0", nullable=False),
        sa.Column("completion_tokens", sa.Integer(), server_default="0", nullable=False),
        sa.Column("credits_cost", sa.Float(), server_default="0.0", nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "idx_llm_usage_chat_quota_time",
        "llm_usage_logs",
        ["chat_id", "counts_toward_quota", "created_at"],
    )

    op.alter_column(
        "chats",
        "agent_daily_limit",
        existing_type=sa.Integer(),
        type_=sa.Float(),
        server_default="1000.0",
        existing_nullable=False,
    )
    # 将存量群组沿用旧默认次数 (60) 的行平滑升级为新默认积分限额 (1000.0)
    op.execute("UPDATE chats SET agent_daily_limit = 1000.0 WHERE agent_daily_limit = 60;")


def downgrade() -> None:
    op.execute("UPDATE chats SET agent_daily_limit = 60 WHERE agent_daily_limit = 1000.0;")
    op.alter_column(
        "chats",
        "agent_daily_limit",
        existing_type=sa.Float(),
        type_=sa.Integer(),
        server_default="60",
        existing_nullable=False,
    )
    op.drop_index("idx_llm_usage_chat_quota_time", table_name="llm_usage_logs")
    op.drop_table("llm_usage_logs")
    op.drop_table("chat_llm_configs")
    op.drop_table("llm_models")
    op.drop_table("llm_providers")
    op.create_table(
        "chat_llm_configs",
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("model", sa.String(128), nullable=False),
        sa.Column("api_key_enc", sa.Text(), nullable=False),
        sa.Column("api_base", sa.String(256), nullable=False),
        sa.Column("reasoning_effort", sa.String(16), nullable=True),
        sa.Column("vision_mode", sa.String(16), nullable=True),
        sa.Column("vision_model", sa.String(128), nullable=True),
        sa.Column("vision_api_key_enc", sa.Text(), nullable=True),
        sa.Column("vision_api_base", sa.String(256), nullable=True),
        sa.Column("vision_timeout", sa.Float(), nullable=True),
        sa.Column("scorer_model", sa.String(128), nullable=True),
        sa.Column("scorer_api_key_enc", sa.Text(), nullable=True),
        sa.Column("scorer_api_base", sa.String(256), nullable=True),
        sa.Column("scorer_reasoning_effort", sa.String(16), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["chat_id"], ["chats.chat_id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("chat_id"),
    )
