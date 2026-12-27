"""Add jobs.row_count_rejected and composite transaction indexes

Revision ID: b7c9e2f4a801
Revises: 213c4b7307f6
Create Date: 2026-12-26

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'b7c9e2f4a801'
down_revision: Union[str, Sequence[str], None] = '213c4b7307f6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'jobs',
        sa.Column('row_count_rejected', sa.Integer(), server_default='0', nullable=False),
    )
    op.create_index(
        'ix_transactions_job_anomaly', 'transactions',
        ['job_id', 'is_anomaly'], unique=False,
    )
    op.create_index(
        'ix_transactions_job_category', 'transactions',
        ['job_id', 'category'], unique=False,
    )


def downgrade() -> None:
    op.drop_index('ix_transactions_job_category', table_name='transactions')
    op.drop_index('ix_transactions_job_anomaly', table_name='transactions')
    op.drop_column('jobs', 'row_count_rejected')
