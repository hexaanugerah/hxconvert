"""add client_hash and cache_key

Revision ID: e5f6a7b8c9d0
Revises: d4e5f6a7b8c9
Create Date: 2026-12-07 10:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'e5f6a7b8c9d0'
down_revision: Union[str, None] = 'd4e5f6a7b8c9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('conversion_jobs', schema=None) as batch_op:
        batch_op.add_column(
            sa.Column('client_hash', sa.String(length=64), nullable=True)
        )
        batch_op.add_column(
            sa.Column('cache_key', sa.String(length=64), nullable=True)
        )
        batch_op.create_index(
            'ix_conversion_jobs_client_hash', ['client_hash'], unique=False
        )


def downgrade() -> None:
    with op.batch_alter_table('conversion_jobs', schema=None) as batch_op:
        batch_op.drop_index('ix_conversion_jobs_client_hash')
        batch_op.drop_column('cache_key')
        batch_op.drop_column('client_hash')
