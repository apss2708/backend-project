"""Users, audit log, webhooks, rejected rows; typed dates + CHECK constraints

Revision ID: c3d8e5a71f02
Revises: b7c9e2f4a801
Create Date: 2026-12-26

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = 'c3d8e5a71f02'
down_revision: Union[str, Sequence[str], None] = 'b7c9e2f4a801'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_JOB_STATUSES = "'pending_upload', 'pending', 'processing', 'completed', 'failed'"
_TXN_STATUSES = "'SUCCESS', 'FAILED', 'PENDING', 'UNKNOWN'"
_RISK_LEVELS = "'low', 'medium', 'high'"


def upgrade() -> None:
    # --- users ------------------------------------------------------------
    op.create_table(
        'users',
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('email', sa.String(length=320), nullable=False),
        sa.Column('password_hash', sa.Text(), nullable=False),
        sa.Column('external_subject', sa.String(length=255), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_users_id'), 'users', ['id'], unique=False)
    op.create_index(op.f('ix_users_email'), 'users', ['email'], unique=True)
    op.create_index(op.f('ix_users_external_subject'), 'users', ['external_subject'], unique=True)

    # --- audit log ----------------------------------------------------------
    op.create_table(
        'audit_logs',
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('user_id', sa.UUID(), nullable=True),
        sa.Column('job_id', sa.UUID(), nullable=True),
        sa.Column('action', sa.String(length=80), nullable=False),
        sa.Column('ip', sa.String(length=64), nullable=True),
        sa.Column('user_agent', sa.String(length=512), nullable=True),
        sa.Column('detail', sa.JSON(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_audit_logs_id'), 'audit_logs', ['id'], unique=False)
    op.create_index(op.f('ix_audit_logs_user_id'), 'audit_logs', ['user_id'], unique=False)
    op.create_index(op.f('ix_audit_logs_job_id'), 'audit_logs', ['job_id'], unique=False)
    op.create_index(op.f('ix_audit_logs_action'), 'audit_logs', ['action'], unique=False)
    op.create_index(op.f('ix_audit_logs_created_at'), 'audit_logs', ['created_at'], unique=False)
    op.create_index('ix_audit_logs_user_created', 'audit_logs', ['user_id', 'created_at'], unique=False)
    op.create_index('ix_audit_logs_job_created', 'audit_logs', ['job_id', 'created_at'], unique=False)

    # --- webhooks -----------------------------------------------------------
    op.create_table(
        'webhook_subscriptions',
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('user_id', sa.UUID(), nullable=True),
        sa.Column('url', sa.String(length=1024), nullable=False),
        sa.Column('secret', sa.String(length=128), nullable=False),
        sa.Column('events', sa.JSON(), nullable=False),
        sa.Column('active', sa.Boolean(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_webhook_subscriptions_id'), 'webhook_subscriptions', ['id'], unique=False)
    op.create_index(op.f('ix_webhook_subscriptions_user_id'), 'webhook_subscriptions', ['user_id'], unique=False)

    op.create_table(
        'webhook_deliveries',
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('subscription_id', sa.UUID(), nullable=False),
        sa.Column('job_id', sa.UUID(), nullable=True),
        sa.Column('event', sa.String(length=80), nullable=False),
        sa.Column('status', sa.String(length=20), nullable=False),
        sa.Column('attempts', sa.Integer(), nullable=False),
        sa.Column('status_code', sa.Integer(), nullable=True),
        sa.Column('error', sa.Text(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(['subscription_id'], ['webhook_subscriptions.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_webhook_deliveries_id'), 'webhook_deliveries', ['id'], unique=False)
    op.create_index(op.f('ix_webhook_deliveries_subscription_id'), 'webhook_deliveries', ['subscription_id'], unique=False)
    op.create_index(op.f('ix_webhook_deliveries_job_id'), 'webhook_deliveries', ['job_id'], unique=False)
    op.create_index(op.f('ix_webhook_deliveries_status'), 'webhook_deliveries', ['status'], unique=False)

    # --- rejected rows --------------------------------------------------------
    op.create_table(
        'rejected_rows',
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('job_id', sa.UUID(), nullable=False),
        sa.Column('row_index', sa.Integer(), nullable=False),
        sa.Column('raw_data', sa.JSON(), nullable=True),
        sa.Column('reason', sa.Text(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['job_id'], ['jobs.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_rejected_rows_id'), 'rejected_rows', ['id'], unique=False)
    op.create_index(op.f('ix_rejected_rows_job_id'), 'rejected_rows', ['job_id'], unique=False)

    # --- jobs: ownership, idempotency, storage, stage -------------------------
    op.add_column('jobs', sa.Column('user_id', sa.UUID(), nullable=True))
    op.add_column('jobs', sa.Column('stage', sa.String(length=50), nullable=True))
    op.add_column('jobs', sa.Column('file_hash', sa.String(length=64), nullable=True))
    op.add_column('jobs', sa.Column('file_path', sa.String(length=1024), nullable=True))
    op.add_column('jobs', sa.Column('storage_key', sa.String(length=1024), nullable=True))
    op.create_foreign_key('fk_jobs_user_id_users', 'jobs', 'users', ['user_id'], ['id'], ondelete='SET NULL')
    op.create_index(op.f('ix_jobs_user_id'), 'jobs', ['user_id'], unique=False)
    op.create_index(op.f('ix_jobs_file_hash'), 'jobs', ['file_hash'], unique=False)
    op.create_index(op.f('ix_jobs_stage'), 'jobs', ['stage'], unique=False)
    op.create_index('ix_jobs_user_created', 'jobs', ['user_id', 'created_at'], unique=False)
    op.create_index('ix_jobs_file_hash_user', 'jobs', ['file_hash', 'user_id'], unique=False)
    op.create_check_constraint('ck_jobs_status', 'jobs', f'status IN ({_JOB_STATUSES})')

    # --- transactions: real DATE, status check, indexes -----------------------
    # Normalize legacy free-form statuses first so the CHECK cannot fail.
    op.execute(f"UPDATE transactions SET status = 'UNKNOWN' WHERE status IS NOT NULL AND status NOT IN ({_TXN_STATUSES})")
    bind = op.get_bind()
    if bind.dialect.name == 'postgresql':
        op.alter_column(
            'transactions', 'date', existing_type=sa.String(length=50),
            type_=sa.Date(), postgresql_using='date::date',
        )
    else:  # sqlite et al.: VARCHAR -> DATE is a no-op storage-wise
        with op.batch_alter_table('transactions') as batch_op:
            batch_op.alter_column('date', existing_type=sa.String(length=50), type_=sa.Date())
    op.create_check_constraint('ck_transactions_status', 'transactions', f'status IN ({_TXN_STATUSES}) OR status IS NULL')
    op.create_index('ix_transactions_job_date', 'transactions', ['job_id', 'date'], unique=False)
    op.create_index('ix_transactions_account_date', 'transactions', ['account_id', 'date'], unique=False)

    # --- summaries: risk check --------------------------------------------------
    op.execute(f"UPDATE job_summaries SET risk_level = 'low' WHERE risk_level NOT IN ({_RISK_LEVELS})")
    op.create_check_constraint('ck_job_summaries_risk_level', 'job_summaries', f'risk_level IN ({_RISK_LEVELS})')


def downgrade() -> None:
    op.drop_constraint('ck_job_summaries_risk_level', 'job_summaries', type_='check')

    op.drop_index('ix_transactions_account_date', table_name='transactions')
    op.drop_index('ix_transactions_job_date', table_name='transactions')
    op.drop_constraint('ck_transactions_status', 'transactions', type_='check')
    bind = op.get_bind()
    if bind.dialect.name == 'postgresql':
        op.alter_column(
            'transactions', 'date', existing_type=sa.Date(),
            type_=sa.String(length=50), postgresql_using='date::varchar',
        )
    else:
        with op.batch_alter_table('transactions') as batch_op:
            batch_op.alter_column('date', existing_type=sa.Date(), type_=sa.String(length=50))

    op.drop_constraint('ck_jobs_status', 'jobs', type_='check')
    op.drop_index('ix_jobs_file_hash_user', table_name='jobs')
    op.drop_index('ix_jobs_user_created', table_name='jobs')
    op.drop_index(op.f('ix_jobs_stage'), table_name='jobs')
    op.drop_index(op.f('ix_jobs_file_hash'), table_name='jobs')
    op.drop_index(op.f('ix_jobs_user_id'), table_name='jobs')
    op.drop_constraint('fk_jobs_user_id_users', 'jobs', type_='foreignkey')
    op.drop_column('jobs', 'storage_key')
    op.drop_column('jobs', 'file_path')
    op.drop_column('jobs', 'file_hash')
    op.drop_column('jobs', 'stage')
    op.drop_column('jobs', 'user_id')

    op.drop_index(op.f('ix_rejected_rows_job_id'), table_name='rejected_rows')
    op.drop_index(op.f('ix_rejected_rows_id'), table_name='rejected_rows')
    op.drop_table('rejected_rows')

    op.drop_index(op.f('ix_webhook_deliveries_status'), table_name='webhook_deliveries')
    op.drop_index(op.f('ix_webhook_deliveries_job_id'), table_name='webhook_deliveries')
    op.drop_index(op.f('ix_webhook_deliveries_subscription_id'), table_name='webhook_deliveries')
    op.drop_index(op.f('ix_webhook_deliveries_id'), table_name='webhook_deliveries')
    op.drop_table('webhook_deliveries')

    op.drop_index(op.f('ix_webhook_subscriptions_user_id'), table_name='webhook_subscriptions')
    op.drop_index(op.f('ix_webhook_subscriptions_id'), table_name='webhook_subscriptions')
    op.drop_table('webhook_subscriptions')

    op.drop_index('ix_audit_logs_job_created', table_name='audit_logs')
    op.drop_index('ix_audit_logs_user_created', table_name='audit_logs')
    op.drop_index(op.f('ix_audit_logs_created_at'), table_name='audit_logs')
    op.drop_index(op.f('ix_audit_logs_action'), table_name='audit_logs')
    op.drop_index(op.f('ix_audit_logs_job_id'), table_name='audit_logs')
    op.drop_index(op.f('ix_audit_logs_user_id'), table_name='audit_logs')
    op.drop_index(op.f('ix_audit_logs_id'), table_name='audit_logs')
    op.drop_table('audit_logs')

    op.drop_index(op.f('ix_users_external_subject'), table_name='users')
    op.drop_index(op.f('ix_users_email'), table_name='users')
    op.drop_index(op.f('ix_users_id'), table_name='users')
    op.drop_table('users')
