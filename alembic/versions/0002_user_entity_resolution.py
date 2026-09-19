"""Add User entity resolution and DialogueChunk participant_user_ids

Revision ID: 0002_user_entity_resolution
Revises: 0001_initial_schema
Create Date: 2026-09-18 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = '0002_user_entity_resolution'
down_revision: Union[str, None] = '0001_initial_schema'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Table: users
    op.create_table(
        'users',
        sa.Column('user_id', sa.BigInteger(), nullable=False),
        sa.Column('current_full_name', sa.String(length=128), nullable=False),
        sa.Column('current_username', sa.String(length=64), nullable=True),
        sa.Column('historical_names', postgresql.JSONB(astext_type=sa.Text()), server_default='[]', nullable=False),
        sa.Column('historical_usernames', postgresql.JSONB(astext_type=sa.Text()), server_default='[]', nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.PrimaryKeyConstraint('user_id')
    )
    op.create_index('idx_users_current_full_name', 'users', ['current_full_name'], unique=False)
    op.create_index('idx_users_current_username', 'users', ['current_username'], unique=False)
    op.create_index('idx_users_historical_names_gin', 'users', ['historical_names'], unique=False, postgresql_using='gin')
    op.create_index('idx_users_historical_usernames_gin', 'users', ['historical_usernames'], unique=False, postgresql_using='gin')

    # Add participant_user_ids column to dialogue_chunks
    op.add_column(
        'dialogue_chunks',
        sa.Column('participant_user_ids', sa.ARRAY(sa.BigInteger()), server_default='{}', nullable=False)
    )
    op.create_index(
        'idx_chunks_participants_gin', 'dialogue_chunks', ['participant_user_ids'],
        unique=False, postgresql_using='gin'
    )
    op.create_index(
        'idx_messages_chat_user_id', 'messages', ['chat_id', 'user_id'], unique=False
    )


def downgrade() -> None:
    op.drop_index('idx_messages_chat_user_id', table_name='messages')
    op.drop_index('idx_chunks_participants_gin', table_name='dialogue_chunks')
    op.drop_column('dialogue_chunks', 'participant_user_ids')
    op.drop_table('users')
