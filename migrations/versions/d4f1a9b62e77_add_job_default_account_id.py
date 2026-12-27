"""Add jobs.default_account_id (per-upload account override)

Revision ID: d4f1a9b62e77
Revises: c3d8e5a71f02
Create Date: 2026-12-26

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = 'd4f1a9b62e77'
down_revision: Union[str, Sequence[str], None] = 'c3d8e5a71f02'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('jobs', sa.Column('default_account_id', sa.String(length=100), nullable=True))


def downgrade() -> None:
    op.drop_column('jobs', 'default_account_id')
