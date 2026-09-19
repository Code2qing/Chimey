"""Initial schema with pgvector and pg_trgm

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-09-18 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from pgvector.sqlalchemy import Vector

# revision identifiers, used by Alembic.
revision: str = '0001_initial_schema'
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Extensions
    op.execute("CREATE EXTENSION IF NOT EXISTS vector;")
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm;")

    # Table: chats
    op.create_table(
        'chats',
        sa.Column('chat_id', sa.BigInteger(), nullable=False),
        sa.Column('title', sa.String(length=255), nullable=False),
        sa.Column('system_prompt', sa.Text(), nullable=True),
        sa.Column('timezone', sa.String(length=64), server_default='Asia/Shanghai', nullable=False),
        sa.Column('ingestion_source', sa.String(length=16), server_default='bot', nullable=False),
        sa.Column('is_active', sa.Boolean(), server_default='true', nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.PrimaryKeyConstraint('chat_id')
    )

    # Table: messages
    op.create_table(
        'messages',
        sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column('chat_id', sa.BigInteger(), nullable=False),
        sa.Column('message_id', sa.BigInteger(), nullable=False),
        sa.Column('user_id', sa.BigInteger(), nullable=False),
        sa.Column('username', sa.String(length=64), nullable=True),
        sa.Column('full_name', sa.String(length=128), nullable=False),
        sa.Column('reply_to_message_id', sa.BigInteger(), nullable=True),
        sa.Column('text', sa.Text(), nullable=False),
        sa.Column('media_type', sa.String(length=32), server_default='text', nullable=False),
        sa.Column('media_meta', postgresql.JSONB(astext_type=sa.Text()), server_default='{}', nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('is_bot_reply', sa.Boolean(), server_default='false', nullable=False),
        sa.Column('chunked', sa.Boolean(), server_default='false', nullable=False),
        sa.ForeignKeyConstraint(['chat_id'], ['chats.chat_id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('chat_id', 'message_id', name='uq_chat_message')
    )
    op.create_index('idx_messages_chat_created_user', 'messages', ['chat_id', 'created_at', 'full_name'], unique=False)
    op.create_index('idx_messages_reply', 'messages', ['chat_id', 'reply_to_message_id'], unique=False)
    op.create_index('idx_messages_media_type', 'messages', ['chat_id', 'media_type'], unique=False)
    op.create_index('idx_messages_text_trgm', 'messages', ['text'], unique=False, postgresql_using='gin', postgresql_ops={'text': 'gin_trgm_ops'})

    # Table: dialogue_chunks
    op.create_table(
        'dialogue_chunks',
        sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column('chat_id', sa.BigInteger(), nullable=False),
        sa.Column('raw_content', sa.Text(), nullable=False),
        sa.Column('start_message_id', sa.BigInteger(), nullable=False),
        sa.Column('end_message_id', sa.BigInteger(), nullable=False),
        sa.Column('start_time', sa.DateTime(timezone=True), nullable=False),
        sa.Column('end_time', sa.DateTime(timezone=True), nullable=False),
        sa.Column('embedding', Vector(1024), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['chat_id'], ['chats.chat_id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id')
    )
    op.create_index(
        'idx_chunks_embedding', 'dialogue_chunks', ['embedding'],
        unique=False, postgresql_using='hnsw',
        postgresql_with={'m': 16, 'ef_construction': 64},
        postgresql_ops={'embedding': 'vector_cosine_ops'}
    )
    op.create_index('idx_chunks_chat_time', 'dialogue_chunks', ['chat_id', 'start_time', 'end_time'], unique=False)
    op.create_index(
        'idx_chunks_raw_trgm', 'dialogue_chunks', ['raw_content'],
        unique=False, postgresql_using='gin',
        postgresql_ops={'raw_content': 'gin_trgm_ops'}
    )


def downgrade() -> None:
    op.drop_table('dialogue_chunks')
    op.drop_table('messages')
    op.drop_table('chats')
    op.execute("DROP EXTENSION IF EXISTS pg_trgm;")
    op.execute("DROP EXTENSION IF EXISTS vector;")
