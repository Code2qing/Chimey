"""Drop bot_accounts table and remove foreign key from chats.bot_id

⚠️ 升级注意：
- upgrade() 会永久删除 bot_accounts 表，执行前请确保所有需要保留的 Bot Token
  已配置到 .env 的 TELEGRAM_BOT_TOKEN / TELEGRAM_BOT_TOKENS；
- upgrade() 会动态发现并删除 chats 表上所有指向 bot_accounts 的外键（兼容 0013
  迁移的 fk_chats_bot_id_bot_accounts 与 init_db() 自动生成的 chats_bot_id_fkey）；
- downgrade() 为满足外键约束会清空 chats.bot_id，且无法恢复已删除的 bot_accounts 记录。

Revision ID: 0018_drop_bot_accounts_table
Revises: 0017_chat_agent_max_iterations
Create Date: 2026-12-12 18:15:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0018_drop_bot_accounts_table"
down_revision: str | None = "0017_chat_agent_max_iterations"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("chats"):
        for fk in inspector.get_foreign_keys("chats"):
            fk_name = fk.get("name")
            if fk.get("referred_table") == "bot_accounts" and fk_name:
                op.drop_constraint(fk_name, "chats", type_="foreignkey")

    if inspector.has_table("bot_accounts"):
        existing_indexes = {idx["name"] for idx in inspector.get_indexes("bot_accounts")}
        for idx_name in ("idx_bot_accounts_active", "idx_bot_accounts_username"):
            if idx_name in existing_indexes:
                op.drop_index(idx_name, table_name="bot_accounts")
        op.drop_table("bot_accounts")


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if not inspector.has_table("bot_accounts"):
        op.create_table(
            "bot_accounts",
            sa.Column("bot_id", sa.BigInteger(), primary_key=True),
            sa.Column("token_enc", sa.Text(), nullable=False),
            sa.Column("username", sa.String(64), nullable=False),
            sa.Column("display_name", sa.String(128), nullable=False),
            sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
            sa.Column("is_default", sa.Boolean(), server_default=sa.text("false"), nullable=False),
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
        op.create_index("idx_bot_accounts_username", "bot_accounts", ["username"])
        op.create_index("idx_bot_accounts_active", "bot_accounts", ["is_active"])

    if inspector.has_table("chats"):
        op.execute(sa.text("UPDATE chats SET bot_id = NULL WHERE bot_id IS NOT NULL"))
        existing_fks = {
            fk.get("name")
            for fk in inspector.get_foreign_keys("chats")
            if fk.get("referred_table") == "bot_accounts"
        }
        if not existing_fks:
            op.create_foreign_key(
                "fk_chats_bot_id_bot_accounts",
                "chats",
                "bot_accounts",
                ["bot_id"],
                ["bot_id"],
                ondelete="SET NULL",
            )
