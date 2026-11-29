"""add_digest_emails_enabled_to_users

Revision ID: c7e4d90a1f52
Revises: e5c1a9d47f20
Create Date: 2026-08-24 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c7e4d90a1f52'
down_revision: Union[str, Sequence[str], None] = 'e5c1a9d47f20'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _users_column_names() -> set:
    conn = op.get_bind()
    return {col['name'] for col in sa.inspect(conn).get_columns('users')}


def upgrade() -> None:
    conn = op.get_bind()
    if 'digest_emails_enabled' in _users_column_names():
        # e5c1a9d47f20's metadata-driven top-up may have added this column
        # already on databases upgraded across that revision.
        return
    with op.batch_alter_table('users') as batch_op:
        batch_op.add_column(sa.Column('digest_emails_enabled', sa.Boolean, server_default='0', nullable=False))
    conn.commit()


def downgrade() -> None:
    conn = op.get_bind()
    if 'digest_emails_enabled' not in _users_column_names():
        return
    # batch_alter_table rebuilds `users`; child FKs make DROP TABLE fail while
    # PRAGMA foreign_keys=ON, so suspend enforcement for the swap.
    conn.exec_driver_sql('PRAGMA foreign_keys=OFF')
    try:
        with op.batch_alter_table('users') as batch_op:
            batch_op.drop_column('digest_emails_enabled')
        conn.commit()
    finally:
        conn.exec_driver_sql('PRAGMA foreign_keys=ON')
