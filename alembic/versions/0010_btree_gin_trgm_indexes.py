"""Add btree_gin extension and composite trgm index on dialogue_chunks

Revision ID: 0010_btree_gin_trgm_indexes
Revises: 0009_chat_agent_user_rate_limit
Create Date: 2026-10-24 10:00:00.000000

"""
from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic. (length <= 32 chars)
revision: str = "0010_btree_gin_trgm_indexes"
down_revision: str | None = "0009_chat_agent_user_rate_limit"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 启用 btree_gin 扩展以支持标量类型 (如 chat_id BigInt) 与 trgm 联合建立 GIN 复合索引
    op.execute("CREATE EXTENSION IF NOT EXISTS btree_gin;")

    # 删除 dialogue_chunks 旧的单列 GIN 索引 (仅 5 万行数据，耗时 ~3 秒)
    op.drop_index("idx_chunks_raw_trgm", table_name="dialogue_chunks", if_exists=True)

    # 创建新的 (chat_id, raw_content) 复合 GIN 索引
    op.create_index(
        "idx_chunks_chat_raw_trgm",
        "dialogue_chunks",
        ["chat_id", "raw_content"],
        unique=False,
        postgresql_using="gin",
        postgresql_ops={"raw_content": "gin_trgm_ops"},
    )


def downgrade() -> None:
    op.drop_index("idx_chunks_chat_raw_trgm", table_name="dialogue_chunks", if_exists=True)

    op.create_index(
        "idx_chunks_raw_trgm",
        "dialogue_chunks",
        ["raw_content"],
        unique=False,
        postgresql_using="gin",
        postgresql_ops={"raw_content": "gin_trgm_ops"},
    )
