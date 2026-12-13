"""Replace pg_trgm indexes with pg_textsearch (BM25 + local jieba search_text) and pg_bigm on PostgreSQL 18

⚠️ 升级前提与注意事项：
- 本迁移需要 PostgreSQL 18 且已安装 pg_textsearch、pg_bigm 扩展
  （推荐使用仓库自带的 docker/postgres/Dockerfile 构建镜像，并配置
  shared_preload_libraries = 'pg_textsearch'）；
- 本迁移会为 dialogue_chunks 新增 search_text 列（默认空串）。存量分块数据请在迁移后
  执行 scripts/backfill_chunk_search_text.py 完成本地 jieba 清洗分词回填（支持 --rebuild-index
  在百万级场景下先删索引批量回填再并行重建 BM25 索引）；
- 若生产库消息量达数百万级，建议在执行迁移前适当调大 maintenance_work_mem
  （如 1GB~2GB），以加速 idx_messages_chat_text_bigm 构建。

Revision ID: 0019_pg18_bm25_and_bigm_search
Revises: 0018_drop_bot_accounts_table
Create Date: 2026-12-13 15:30:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic. (length <= 32 chars)
revision: str = "0019_pg18_bm25_and_bigm_search"
down_revision: str | None = "0018_drop_bot_accounts_table"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS btree_gin;")
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_textsearch;")
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_bigm;")

    # 1. dialogue_chunks: 新增 search_text 预分词列（供本地 jieba 写入）
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    chunk_columns = {col["name"] for col in inspector.get_columns("dialogue_chunks")}
    if "search_text" not in chunk_columns:
        op.add_column(
            "dialogue_chunks",
            sa.Column("search_text", sa.Text(), server_default="", nullable=False),
        )

    # 2. dialogue_chunks: 移除旧 trgm 索引，改建 pg_textsearch BM25 索引（使用 PG 内置 simple 分词）
    op.drop_index("idx_chunks_chat_raw_trgm", table_name="dialogue_chunks", if_exists=True)
    op.drop_index("idx_chunks_raw_trgm", table_name="dialogue_chunks", if_exists=True)
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_chunks_search_bm25 "
        "ON dialogue_chunks USING bm25 (search_text) "
        "WITH (text_config = 'simple');"
    )

    # 3. messages: 移除单列 trgm 索引，改建 (chat_id, lower(text) gin_bigm_ops) 复合 GIN 索引
    op.drop_index("idx_messages_text_trgm", table_name="messages", if_exists=True)
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_messages_chat_text_bigm "
        "ON messages USING gin (chat_id, lower(text) gin_bigm_ops);"
    )


def downgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm;")
    op.execute("CREATE EXTENSION IF NOT EXISTS btree_gin;")

    op.drop_index("idx_chunks_search_bm25", table_name="dialogue_chunks", if_exists=True)

    bind = op.get_bind()
    inspector = sa.inspect(bind)
    chunk_columns = {col["name"] for col in inspector.get_columns("dialogue_chunks")}
    if "search_text" in chunk_columns:
        op.drop_column("dialogue_chunks", "search_text")

    op.create_index(
        "idx_chunks_chat_raw_trgm",
        "dialogue_chunks",
        ["chat_id", "raw_content"],
        unique=False,
        if_not_exists=True,
        postgresql_using="gin",
        postgresql_ops={"raw_content": "gin_trgm_ops"},
    )

    op.drop_index("idx_messages_chat_text_bigm", table_name="messages", if_exists=True)
    op.create_index(
        "idx_messages_text_trgm",
        "messages",
        ["text"],
        unique=False,
        if_not_exists=True,
        postgresql_using="gin",
        postgresql_ops={"text": "gin_trgm_ops"},
    )
