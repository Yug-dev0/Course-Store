"""Repair uq_single_flight as a PARTIAL unique index on PostgreSQL.

Why this exists:

Migration 1ed6ff9a20b8 created the single-flight index via
op.create_index(..., sqlite_where=text("status IN ('queued', 'running')")).
`sqlite_where` is a SQLite-only dialect kwarg and is silently IGNORED on
every other dialect — so on a fresh PostgreSQL chain that migration
materializes a FULL unique index on agent_runs.user_id.

Consequence on Postgres: after a user's first agent run completes (status
moves to 'succeeded'), the completed row still occupies the unique slot and
EVERY future enqueue_run for that user raises IntegrityError forever —
the user is permanently stuck in single-flight limbo.

This migration is dialect-conditional repair:

- On SQLite: no-op. SQLite already has the correct partial index (the model's
  sqlite_where clause, honored by both create_all and 1ed6ff9a20b8).
- On PostgreSQL: drops whatever uq_single_flight currently is (full or
  partial) and recreates it as a true partial unique index
  (WHERE status IN ('queued', 'running')), matching the model's new
  postgresql_where declaration.

The model layer (app/models/agent_run.py) now declares BOTH sqlite_where and
postgresql_where, so Base.metadata.create_all produces the correct partial
index on fresh databases of either dialect; this migration repairs existing
PostgreSQL chains that were stamped through 1ed6ff9a20b8/e5c1a9d47f20.

Revision ID: b7e4f21c9d63
Revises: c7e4d90a1f52
Create Date: 2026-08-24 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'b7e4f21c9d63'
down_revision: Union[str, Sequence[str], None] = 'c7e4d90a1f52'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return  # sqlite already has the partial index
    op.execute("DROP INDEX IF EXISTS uq_single_flight")
    op.execute("CREATE UNIQUE INDEX uq_single_flight ON agent_runs (user_id) WHERE status IN ('queued', 'running')")


def downgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute("DROP INDEX IF EXISTS uq_single_flight")
    op.execute("CREATE UNIQUE INDEX uq_single_flight ON agent_runs (user_id)")
