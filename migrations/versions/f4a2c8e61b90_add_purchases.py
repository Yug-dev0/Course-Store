"""Add purchases table.

Records completed course purchases per user. A composite UNIQUE constraint
uq_user_product_purchase (user_id, product_id) guarantees a learner can never
own the same course twice; the purchase router treats an IntegrityError on
this constraint as the race-safe "already owned" signal.

Existence-guarded like c3d8a51f7b24: on databases where app startup's
metadata-driven create_all already created purchases from the registered
model, creation is skipped there and this migration is a no-op.

Revision ID: f4a2c8e61b90
Revises: c3d8a51f7b24
Create Date: 2026-08-25 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'f4a2c8e61b90'
down_revision: Union[str, Sequence[str], None] = 'c3d8a51f7b24'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _table_names() -> set:
    conn = op.get_bind()
    return set(sa.inspect(conn).get_table_names())


def upgrade() -> None:
    if 'purchases' not in _table_names():
        op.create_table(
            'purchases',
            sa.Column('id', sa.Integer(), nullable=False),
            sa.Column('user_id', sa.Integer(), nullable=False),
            sa.Column('product_id', sa.Integer(), nullable=False),
            sa.Column('purchased_at', sa.DateTime(timezone=True), nullable=False),
            sa.ForeignKeyConstraint(['user_id'], ['users.id'], ),
            sa.ForeignKeyConstraint(['product_id'], ['products.id'], ),
            sa.PrimaryKeyConstraint('id'),
            sa.UniqueConstraint('user_id', 'product_id', name='uq_user_product_purchase'),
        )
        op.create_index(op.f('ix_purchases_id'), 'purchases', ['id'], unique=False)
        op.create_index(op.f('ix_purchases_user_id'), 'purchases', ['user_id'], unique=False)
        op.create_index(op.f('ix_purchases_product_id'), 'purchases', ['product_id'], unique=False)


def downgrade() -> None:
    if 'purchases' in _table_names():
        op.drop_index(op.f('ix_purchases_product_id'), table_name='purchases')
        op.drop_index(op.f('ix_purchases_user_id'), table_name='purchases')
        op.drop_index(op.f('ix_purchases_id'), table_name='purchases')
        op.drop_table('purchases')
