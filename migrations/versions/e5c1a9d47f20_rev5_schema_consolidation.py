"""Rev5 schema consolidation: complete schema for empty DBs, safe repair for existing ones.

On an EMPTY database this produces the full model schema (all tables with
their columns, constraints and indexes — including the uq_single_flight
partial index on agent_runs). On an EXISTING database every step is a
no-op or a purely additive patch:

  1. Create any model table that does not exist yet (from Base.metadata).
  2. Top up missing columns on existing tables via ALTER TABLE ADD COLUMN,
     with a safe DEFAULT injected for NOT NULL columns.
  3. Add ix_agent_runs_status_lease if agent_runs predates it.
  4. Drop the retired vector_outbox zombie table.

downgrade() is intentionally irreversible (consolidation of history);
it raises NotImplementedError.

Only imports sqlalchemy / alembic / app.core.database / app.models.

Revision ID: e5c1a9d47f20
Revises: d73730cf1020
Create Date: 2026-08-22 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

from app.core.database import Base
import app.models  # noqa: F401 — register all models on Base.metadata

# revision identifiers, used by Alembic.
revision: str = 'e5c1a9d47f20'
down_revision: Union[str, Sequence[str], None] = 'd73730cf1020'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _default_clause_for(column) -> str:
    """Safe DEFAULT clause for ALTER TABLE ADD COLUMN ... NOT NULL.

    Mirrors app.main:_default_clause_for but inlined so this migration does
    not import the whole application. Extended to cover JSON columns (stored
    as TEXT by SQLite) which the original skips.
    """
    if column.nullable is not False:
        return ""
    default = getattr(column, "default", None)
    if default is not None and getattr(default, "is_scalar", False) and default.arg is not None:
        return f" DEFAULT {default.arg!r}" if isinstance(default.arg, str) else f" DEFAULT {default.arg}"
    from sqlalchemy.sql.sqltypes import Boolean, Integer, Float, String, JSON
    if isinstance(column.type, Boolean):
        return " DEFAULT 0"
    if isinstance(column.type, (Integer, Float)):
        return " DEFAULT 0"
    if isinstance(column.type, String):
        return " DEFAULT ''"
    if isinstance(column.type, JSON):
        return " DEFAULT '[]'"
    # Unknown safe default — add the column as nullable instead of failing
    return ""


def upgrade() -> None:
    conn = op.get_bind()
    dialect = conn.dialect
    inspector = sa.inspect(conn)

    # --- 1) Missing tables: create straight from model metadata ----------
    missing_tables = [
        table for table in Base.metadata.sorted_tables
        if not inspector.has_table(table.name)
    ]
    for table in missing_tables:
        Base.metadata.tables[table.name].create(bind=conn)

    # --- 2) Column top-up pass on existing tables ------------------------
    inspector = sa.inspect(conn)
    for table in Base.metadata.sorted_tables:
        if not inspector.has_table(table.name):
            continue
        existing_cols = {col["name"] for col in inspector.get_columns(table.name)}
        for column in table.columns:
            if column.name in existing_cols:
                continue
            col_type = column.type.compile(dialect)
            ddl = (
                f'ALTER TABLE "{table.name}" ADD COLUMN "{column.name}" '
                f"{col_type}{_default_clause_for(column)}"
            )
            conn.execute(sa.text(ddl))
            conn.commit()

    # --- 3) Index top-up: agent_runs lease-scan index --------------------
    if inspector.has_table("agent_runs"):
        idx_names = {ix["name"] for ix in inspector.get_indexes("agent_runs")}
        if "ix_agent_runs_status_lease" not in idx_names:
            op.create_index(
                'ix_agent_runs_status_lease', 'agent_runs',
                ['status', 'lease_until'], unique=False,
            )

    # --- 4) Drop retired zombie table ------------------------------------
    if inspector.has_table("vector_outbox"):
        op.drop_table("vector_outbox")


def downgrade() -> None:
    # Irreversible consolidation: rebuilding dropped intermediate states
    # would fabricate history. Restore from backup instead.
    raise NotImplementedError(
        "e5c1a9d47f20 is an irreversible consolidation migration; "
        "restore the database from a pre-migration backup instead."
    )
