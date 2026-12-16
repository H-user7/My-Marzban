"""add indexes for user review and per-user usage queries

Revision ID: a3f1c9d2e7b4
Revises: 2b231de97dc3
Create Date: 2026-12-13 12:00:00.000000

"""
from alembic import op

# revision identifiers, used by Alembic.
revision = 'a3f1c9d2e7b4'
down_revision = '2b231de97dc3'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index('ix_users_status_expire', 'users', ['status', 'expire'])
    op.create_index('ix_node_user_usages_user_id_created_at', 'node_user_usages', ['user_id', 'created_at'])


def downgrade() -> None:
    # MySQL keeps this index for the user_id foreign key, so put a plain one back before dropping it
    op.create_index('ix_node_user_usages_user_id', 'node_user_usages', ['user_id'])
    op.drop_index('ix_node_user_usages_user_id_created_at', table_name='node_user_usages')
    op.drop_index('ix_users_status_expire', table_name='users')
