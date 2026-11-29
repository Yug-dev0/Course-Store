"""Add learning paths and ordered path_steps.

Creates two editorial tables:

- paths: curated course sequences (slug, title, description, category).
- path_steps: ordered product references within a path, with a composite
  unique constraint uq_path_step_order (path_id, step_order) so a path can
  never contain duplicate step positions.

Existence-guarded like c7e4d90a1f52: on databases upgraded across
e5c1a9d47f20, its metadata-driven table/column top-up may have already
created paths/path_steps from the registered models — skip creation there.

Revision ID: c3d8a51f7b24
Revises: b7e4f21c9d63
Create Date: 2026-08-25 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'c3d8a51f7b24'
down_revision: Union[str, Sequence[str], None] = 'b7e4f21c9d63'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _table_names() -> set:
    conn = op.get_bind()
    return set(sa.inspect(conn).get_table_names())


def upgrade() -> None:
    tables = _table_names()

    if 'paths' not in tables:
        op.create_table(
            'paths',
            sa.Column('id', sa.Integer(), nullable=False),
            sa.Column('slug', sa.String(), nullable=False),
            sa.Column('title', sa.String(), nullable=False),
            sa.Column('description', sa.Text(), nullable=False),
            sa.Column('category', sa.String(), nullable=False),
            sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
            sa.PrimaryKeyConstraint('id'),
        )
        op.create_index(op.f('ix_paths_id'), 'paths', ['id'], unique=False)
        op.create_index(op.f('ix_paths_slug'), 'paths', ['slug'], unique=True)
        op.create_index(op.f('ix_paths_category'), 'paths', ['category'], unique=False)

    if 'path_steps' not in tables:
        op.create_table(
            'path_steps',
            sa.Column('id', sa.Integer(), nullable=False),
            sa.Column('path_id', sa.Integer(), nullable=False),
            sa.Column('product_id', sa.Integer(), nullable=False),
            sa.Column('step_order', sa.Integer(), nullable=False),
            sa.ForeignKeyConstraint(['path_id'], ['paths.id'], ),
            sa.ForeignKeyConstraint(['product_id'], ['products.id'], ),
            sa.PrimaryKeyConstraint('id'),
            sa.UniqueConstraint('path_id', 'step_order', name='uq_path_step_order'),
        )
        op.create_index(op.f('ix_path_steps_id'), 'path_steps', ['id'], unique=False)
        op.create_index(op.f('ix_path_steps_path_id'), 'path_steps', ['path_id'], unique=False)
        op.create_index(op.f('ix_path_steps_product_id'), 'path_steps', ['product_id'], unique=False)


def downgrade() -> None:
    tables = _table_names()

    if 'path_steps' in tables:
        op.drop_index(op.f('ix_path_steps_product_id'), table_name='path_steps')
        op.drop_index(op.f('ix_path_steps_path_id'), table_name='path_steps')
        op.drop_index(op.f('ix_path_steps_id'), table_name='path_steps')
        op.drop_table('path_steps')

    if 'paths' in tables:
        op.drop_index(op.f('ix_paths_category'), table_name='paths')
        op.drop_index(op.f('ix_paths_slug'), table_name='paths')
        op.drop_index(op.f('ix_paths_id'), table_name='paths')
        op.drop_table('paths')
