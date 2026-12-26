"""Optimize users/messages/dialogue_chunks indexes and add users.alias_search_text.

Revision ID: 0005_optimize_indexes
Revises: 0004_drop_chunk_raw_content
Create Date: 2026-12-27 01:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from src.db.search_constants import BIGM_USERS_INDEX_NAME

revision: str = "0005_optimize_indexes"
down_revision: str | None = "0004_drop_chunk_raw_content"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_BACKFILL_USER_ALIAS_TEXT_SQL = """
UPDATE users u
SET alias_search_text = COALESCE((
    SELECT string_agg(val, E'\\n' ORDER BY val)
    FROM (
        SELECT DISTINCT lower(trim(regexp_replace(raw_val, E'[\\r\\n]+', ' ', 'g'))) AS val
        FROM (
            SELECT u.current_full_name AS raw_val
            UNION ALL
            SELECT u.current_username AS raw_val
            UNION ALL
            SELECT jsonb_array_elements_text(COALESCE(u.historical_names, '[]'::jsonb)) AS raw_val
            UNION ALL
            SELECT jsonb_array_elements_text(COALESCE(u.historical_usernames, '[]'::jsonb)) AS raw_val
        ) all_vals
        WHERE raw_val IS NOT NULL
          AND trim(regexp_replace(raw_val, E'[\\r\\n]+', ' ', 'g')) <> ''
    ) dedup
), '');
"""


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("alias_search_text", sa.Text(), nullable=False, server_default=""),
    )
    op.execute(_BACKFILL_USER_ALIAS_TEXT_SQL)

    # 先建新索引、再删旧索引，使用 CONCURRENTLY 避免阻塞线上读写
    with op.get_context().autocommit_block():
        # 1. users: 4 个失效索引 -> 单个 pg_bigm GIN 索引
        op.execute(
            f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {BIGM_USERS_INDEX_NAME} "
            "ON users USING gin (alias_search_text gin_bigm_ops);"
        )
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS idx_users_current_full_name;")
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS idx_users_current_username;")
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS idx_users_historical_names_gin;")
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS idx_users_historical_usernames_gin;")

        # 2. messages: 紧凑有序时间索引、按人+时间索引、非空 reply 部分索引、未分块有序部分索引，清理零引用 media_type
        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_messages_chat_created_msg "
            "ON messages (chat_id, created_at, message_id);"
        )
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS idx_messages_chat_created_user;")

        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_messages_chat_user_created_msg "
            "ON messages (chat_id, user_id, created_at, message_id);"
        )
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS idx_messages_chat_user_id;")

        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_messages_reply_not_null "
            "ON messages (chat_id, reply_to_message_id, message_id) "
            "WHERE reply_to_message_id IS NOT NULL;"
        )
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS idx_messages_reply;")

        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_messages_unchunked_chat_created_msg "
            "ON messages (chat_id, created_at, message_id) "
            "WHERE chunked IS FALSE;"
        )
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS idx_messages_unchunked_chat_created;")

        op.execute("DROP INDEX CONCURRENTLY IF EXISTS idx_messages_media_type;")

        # 3. dialogue_chunks: 覆盖单边时间下界过滤 (chat_id, end_time >= :start_time)
        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_chunks_chat_end_time "
            "ON dialogue_chunks (chat_id, end_time);"
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS idx_chunks_chat_end_time;")

        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_messages_media_type "
            "ON messages (chat_id, media_type);"
        )
        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_messages_unchunked_chat_created "
            "ON messages (chat_id, created_at) "
            "WHERE chunked IS FALSE;"
        )
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS idx_messages_unchunked_chat_created_msg;")

        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_messages_reply "
            "ON messages (chat_id, reply_to_message_id);"
        )
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS idx_messages_reply_not_null;")

        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_messages_chat_user_id "
            "ON messages (chat_id, user_id);"
        )
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS idx_messages_chat_user_created_msg;")

        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_messages_chat_created_user "
            "ON messages (chat_id, created_at, full_name);"
        )
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS idx_messages_chat_created_msg;")

        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_users_current_full_name "
            "ON users (current_full_name);"
        )
        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_users_current_username "
            "ON users (current_username);"
        )
        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_users_historical_names_gin "
            "ON users USING gin (historical_names);"
        )
        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_users_historical_usernames_gin "
            "ON users USING gin (historical_usernames);"
        )
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {BIGM_USERS_INDEX_NAME};")

    op.drop_column("users", "alias_search_text")
